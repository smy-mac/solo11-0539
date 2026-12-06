"""Contract windows, voucher issuance, collection and make-up cover.

A contract is registered with an inclusive tick window and a standard volume.
A voucher is issued only when the whole face volume can be supported by
committed custody signatures (latest qualification per physical tick).  Ticks
are pooled, may be split exactly, and the same cubic metre never supports two
vouchers.  Every physical or reading event re-solves support; collected
vouchers are topped up first, then uncollected ones.  Corrections never
reject a reading because a voucher would become short, but while any issued
voucher is short no new voucher may be issued.
"""
import json
from fractions import Fraction as F

from .inputs import Rejected
from .storage import pack


SEARCH_LIMIT = 12


def initialize(db, scene):
    """Contract tables need no per-scene configuration; nothing to seed."""
    return None


# ---------------------------------------------------------------------------
# Exact max flow over tick pools (small teaching graphs, Fraction capacities)
# ---------------------------------------------------------------------------

class _Flow:
    def __init__(self):
        self.graph = []

    def node(self):
        self.graph.append([])
        return len(self.graph) - 1

    def edge(self, u, v, capacity):
        forward = [v, capacity, F(0), len(self.graph[v])]
        reverse = [u, F(0), F(0), len(self.graph[u])]
        self.graph[u].append(forward)
        self.graph[v].append(reverse)
        return forward

    def run(self, source, sink):
        while True:
            parent = [None] * len(self.graph)
            parent[source] = (-1, -1)
            queue = [source]
            for u in queue:
                for index, edge in enumerate(self.graph[u]):
                    if parent[edge[0]] is None and edge[1] - edge[2] > 0:
                        parent[edge[0]] = (u, index)
                        queue.append(edge[0])
            if parent[sink] is None:
                break
            bottleneck = None
            node = sink
            while node != source:
                u, index = parent[node]
                edge = self.graph[u][index]
                residual = edge[1] - edge[2]
                bottleneck = residual if bottleneck is None else min(bottleneck, residual)
                node = u
            node = sink
            while node != source:
                u, index = parent[node]
                edge = self.graph[u][index]
                edge[2] += bottleneck
                self.graph[node][edge[3]][2] -= bottleneck
                node = u


def _flow(pools, specs):
    """Allocate each spec from ticks inside its window.

    Returns (allocations, used, value) where allocations maps voucher id to
    {tick: Fraction} and used maps tick to the consumed Fraction.
    """
    specs = sorted(specs, key=lambda spec: spec['id'])
    ticks = sorted(tick for tick, volume in pools.items() if volume > 0)
    if not specs or not ticks or sum((spec['volume'] for spec in specs), F(0)) <= 0:
        return {}, {}, F(0)
    network = _Flow()
    source = network.node()
    voucher_nodes = [network.node() for _ in specs]
    tick_nodes = [network.node() for _ in ticks]
    sink = network.node()
    links = {}
    for node, spec in zip(voucher_nodes, specs):
        network.edge(source, node, spec['volume'])
        for index, tick in enumerate(ticks):
            if spec['first_tick'] <= tick <= spec['last_tick']:
                links[(spec['id'], tick)] = network.edge(node, tick_nodes[index], spec['volume'])
    tick_edges = {}
    for index, tick in enumerate(ticks):
        tick_edges[tick] = network.edge(tick_nodes[index], sink, pools[tick])
    network.run(source, sink)
    allocations = {}
    for spec in specs:
        support = {tick: edge[2] for (vid, tick), edge in links.items()
                   if vid == spec['id'] and edge[2] > 0}
        allocations[spec['id']] = support
    used = {tick: edge[2] for tick, edge in tick_edges.items()}
    return allocations, used, sum(used.values(), F(0))


def _tiered(pools, specs):
    collected = [spec for spec in specs if spec['collected']]
    later = [spec for spec in specs if not spec['collected']]
    first, used, _ = _flow(pools, collected)
    residual = {tick: volume - used.get(tick, F(0)) for tick, volume in pools.items()}
    second, _, _ = _flow(residual, later)
    merged = dict(first)
    merged.update(second)
    return merged


def _allocate(pools, specs):
    """Prefer one full allocation when possible, else collected-first tiers."""
    if not specs:
        return {}, {}, F(0), F(0)
    demand = sum((spec['volume'] for spec in specs), F(0))
    allocations, used, value = _flow(pools, specs)
    if value < demand:
        allocations = _tiered(pools, specs)
        used = {}
        value = F(0)
        for support in allocations.values():
            for tick, amount in support.items():
                used[tick] = used.get(tick, F(0)) + amount
                value += amount
    return allocations, used, value, demand


# ---------------------------------------------------------------------------
# Ledger views
# ---------------------------------------------------------------------------

def _contracts(db, scene, revision=None):
    rows = db.execute('''SELECT contract_id, first_tick, last_tick, volume,
                                registered_version, issued_version, voucher_id
                         FROM contracts WHERE scene=? ORDER BY rowid''', (scene,))
    result = []
    for row in rows:
        if revision is not None and row['registered_version'] > revision:
            continue
        issued = row['issued_version']
        visible = issued if revision is None or (issued is not None and issued <= revision) else None
        result.append(dict(row, issued_version=visible,
                           voucher_id=row['voucher_id'] if visible is not None else None))
    return result


def _vouchers(db, scene, revision=None):
    rows = db.execute('''SELECT v.voucher_id, v.contract_id, v.volume, v.issued_version,
                                v.collected_version, c.first_tick, c.last_tick
                         FROM vouchers v JOIN contracts c USING(scene, contract_id)
                         WHERE v.scene=? ORDER BY v.rowid''', (scene,))
    result = []
    for row in rows:
        if revision is not None and row['issued_version'] > revision:
            continue
        collected = row['collected_version']
        if revision is not None and collected is not None and collected > revision:
            collected = None
        result.append(dict(row, collected_version=collected, collected=collected is not None))
    return result


def _tick_pools(db, scene, revision=None):
    condition = '' if revision is None else 'AND r.version<=?'
    args = [scene] if revision is None else [scene, revision]
    rows = db.execute(f'''SELECT q.tick, q.data AS decision
                          FROM qualifications q
                          JOIN (SELECT tick, MAX(reading_revision) AS revision
                                FROM readings r WHERE r.scene=? {condition}
                                GROUP BY tick) latest
                            ON latest.tick=q.tick AND latest.revision=q.reading_revision
                          WHERE q.scene=? ORDER BY q.tick''',
                      (scene, *([revision] if revision is not None else []), scene))
    pools = {}
    for row in rows:
        decision = json.loads(row['decision'])
        amount = max(F(decision['accepted']), F(0))
        pools[row['tick']] = amount
    return pools


def _latest_states(db, scene, revision=None):
    condition = '' if revision is None else 'AND version<=?'
    args = [scene] if revision is None else [scene, revision]
    rows = db.execute(f'''SELECT s.voucher_id, s.data
                          FROM voucher_states s
                          JOIN (SELECT voucher_id, MAX(version) AS version
                                FROM voucher_states WHERE scene=? {condition}
                                GROUP BY voucher_id) latest
                            ON latest.voucher_id=s.voucher_id AND latest.version=s.version
                          WHERE s.scene=? ORDER BY s.rowid''',
                      (scene, *([revision] if revision is not None else []), scene))
    return {row['voucher_id']: json.loads(row['data']) for row in rows}


def _specs(db, scene):
    return [dict(id=row['voucher_id'], contract_id=row['contract_id'], volume=F(row['volume']),
                 first_tick=row['first_tick'], last_tick=row['last_tick'],
                 collected=row['collected'])
            for row in _vouchers(db, scene)]


def _persist(db, scene, version, allocations, vouchers):
    for voucher in vouchers:
        support = allocations.get(voucher['id'], {})
        allocated = sum(support.values(), F(0))
        shortfall = voucher['volume'] - allocated
        state = dict(voucher_id=voucher['id'], contract_id=voucher['contract_id'],
                     volume=str(voucher['volume']), collected=voucher['collected'],
                     support=[dict(tick=tick, amount=str(amount))
                              for tick, amount in sorted(support.items()) if amount > 0],
                     allocated=str(allocated), shortfall=str(shortfall),
                     status='FULL' if shortfall == 0 else 'SHORT')
        db.execute('INSERT OR REPLACE INTO voucher_states VALUES (?,?,?,?)',
                   (scene, voucher['id'], version, pack(state)))
        yield state


def reconcile(db, scene, version):
    """Re-solve all voucher support after a physical, reading or contract event."""
    vouchers = _specs(db, scene)
    pools = _tick_pools(db, scene)
    allocations, used, allocated, demand = _allocate(pools, vouchers)
    states = list(_persist(db, scene, version, allocations, vouchers))
    short = [state for state in states if state['shortfall'] != '0']
    return dict(states=states, allocated=str(allocated), demand=str(demand),
                shortfall=str(demand - allocated),
                short=[state['voucher_id'] for state in short],
                short_count=len(short), vouchers=len(states),
                ticks=[dict(tick=tick, accepted=str(volume), allocated=str(used.get(tick, F(0))),
                            free=str(volume - used.get(tick, F(0))))
                       for tick, volume in sorted(pools.items())])


def brief(result):
    return dict(vouchers=result['vouchers'], allocated=result['allocated'],
                demand=result['demand'], shortfall=result['shortfall'],
                short=result['short'])


def snapshot(db, scene, revision=None):
    """Current (or as-of-revision) contract cover ledger for show and audit."""
    contracts = _contracts(db, scene, revision)
    vouchers = _vouchers(db, scene, revision)
    states = _latest_states(db, scene, revision)
    pools = _tick_pools(db, scene, revision)
    entries = []
    for voucher in vouchers:
        state = states.get(voucher['voucher_id'])
        if state is None:
            state = dict(voucher_id=voucher['voucher_id'], contract_id=voucher['contract_id'],
                         volume=str(F(voucher['volume'])), collected=voucher['collected'],
                         support=[], allocated='0', shortfall=str(F(voucher['volume'])),
                         status='SHORT')
        entries.append(state)
    used = {}
    for state in entries:
        for point in state['support']:
            used[point['tick']] = used.get(point['tick'], F(0)) + F(point['amount'])
    ticks = [dict(tick=tick, accepted=str(volume), allocated=str(used.get(tick, F(0))),
                  free=str(volume - used.get(tick, F(0))))
             for tick, volume in sorted(pools.items())]
    contract_rows = [dict(contract_id=row['contract_id'], first_tick=row['first_tick'],
                          last_tick=row['last_tick'], volume=str(F(row['volume'])),
                          state='ISSUED' if row['issued_version'] is not None else 'PENDING',
                          voucher_id=row['voucher_id'])
                     for row in contracts]
    face = sum((F(entry['volume']) for entry in entries), F(0))
    allocated = sum((F(entry['allocated']) for entry in entries), F(0))
    shortfall = sum((F(entry['shortfall']) for entry in entries), F(0))
    pending = sum(1 for row in contract_rows if row['state'] == 'PENDING')
    totals = dict(contracts=len(contract_rows), pending=pending, vouchers=len(entries),
                  collected=sum(1 for entry in entries if entry['collected']),
                  short=sum(1 for entry in entries if entry['status'] == 'SHORT'),
                  face=str(face), allocated=str(allocated), shortfall=str(shortfall),
                  basis='EARLIEST_DEADLINE_FIRST_MAX_COUNT')
    return dict(contracts=contract_rows, vouchers=entries, ticks=ticks, totals=totals)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def register(db, scene, version, payload):
    rows = []
    for item in payload['contracts']:
        if item['first_tick'] > item['last_tick']:
            raise Rejected('contract window is reversed')
        existing = db.execute('SELECT 1 FROM contracts WHERE scene=? AND contract_id=?',
                              (scene, item['contract_id'])).fetchone()
        if existing:
            raise Rejected('contract already registered')
        db.execute('INSERT INTO contracts VALUES (?,?,?,?,?,?,?,?)',
                   (scene, item['contract_id'], item['first_tick'], item['last_tick'],
                    item['volume'], version, None, None))
        rows.append(dict(contract_id=item['contract_id'], first_tick=item['first_tick'],
                         last_tick=item['last_tick'], volume=item['volume'], state='PENDING'))
    return dict(action='register', status='REGISTERED', contracts=rows)


def _priority(spec):
    return (spec['last_tick'], spec['first_tick'], spec['id'])


def _all_full(pools, specs):
    if not specs:
        return True
    _, _, value, demand = _allocate(pools, specs)
    return value == demand


def _choose(pools, mandatory, candidates):
    """Largest set of candidates that all fit alongside fully-supported mandatory.

    Candidates are ordered by closing deadline (then window start and id); a
    depth-first include-first search keeps the first maximum-cardinality
    solution, which therefore protects contracts closing soonest.
    """
    ordered = sorted(candidates, key=_priority)
    if not ordered:
        return set(), ordered
    if len(ordered) > SEARCH_LIMIT:
        selected = []
        for spec in ordered:
            if _all_full(pools, [*mandatory, *selected, spec]):
                selected.append(spec)
        return {spec['id'] for spec in selected}, ordered
    best = []
    smallest = min(spec['volume'] for spec in ordered)
    spare = sum(pools.values(), F(0)) - sum((spec['volume'] for spec in mandatory), F(0))
    if spare < smallest:
        return set(), ordered
    memo = {}

    def whole(selected):
        key = frozenset(spec['id'] for spec in selected)
        if key not in memo:
            memo[key] = _all_full(pools, [*mandatory, *selected])
        return memo[key]

    def search(index, selected, volume):
        nonlocal best
        if len(selected) + (len(ordered) - index) <= len(best):
            return
        if index == len(ordered):
            if len(selected) > len(best):
                best = list(selected)
            return
        spec = ordered[index]
        if spare - volume >= spec['volume'] and whole([*selected, spec]):
            search(index + 1, [*selected, spec], volume + spec['volume'])
        search(index + 1, selected, volume)

    search(0, [], F(0))
    return {spec['id'] for spec in best}, ordered


def issue(db, scene, version, payload):
    ids = payload['contract_ids']
    if len(set(ids)) != len(ids):
        raise Rejected('duplicate contract id in issuance group')
    group = []
    for contract_id in ids:
        row = db.execute('SELECT * FROM contracts WHERE scene=? AND contract_id=?',
                         (scene, contract_id)).fetchone()
        if row is None:
            raise Rejected('unknown contract')
        if row['issued_version'] is not None:
            raise Rejected('contract already issued')
        group.append(dict(id=contract_id, volume=F(row['volume']), collected=False,
                          first_tick=row['first_tick'], last_tick=row['last_tick']))
    if not group:
        raise Rejected('empty issuance group')

    before = reconcile(db, scene, version)
    if before['short']:
        raise Rejected('existing voucher is short; no new issuance')

    mandatory = _specs(db, scene)
    pools = _tick_pools(db, scene)
    chosen, ordered = _choose(pools, mandatory, group)

    for spec in ordered:
        if spec['id'] not in chosen:
            continue
        db.execute('UPDATE contracts SET issued_version=?, voucher_id=? WHERE scene=? AND contract_id=?',
                   (version, spec['id'], scene, spec['id']))
        db.execute('INSERT INTO vouchers VALUES (?,?,?,?,?,?)',
                   (scene, spec['id'], spec['id'], str(spec['volume']), version, None))

    after = reconcile(db, scene, version)
    states = {state['voucher_id']: state for state in after['states']}
    issued = [states[spec['id']] for spec in sorted(
        (spec for spec in ordered if spec['id'] in chosen), key=_priority)]
    unissued = []
    for spec in ordered:
        if spec['id'] in chosen:
            continue
        feasible = _all_full(pools, [*mandatory, dict(spec, collected=False)])
        unissued.append(dict(contract_id=spec['id'],
                             reason='POLICY_TIEBREAK' if feasible else 'INSUFFICIENT_SUPPORT'))
    status = 'UNISSUED' if not issued else ('ISSUED' if not unissued else 'PARTIAL')
    return dict(action='issue', status=status, basis='EARLIEST_DEADLINE_FIRST_MAX_COUNT',
                policy='maximum number of fully covered contracts; tie-break protects '
                       'the contract whose window closes first',
                issued=issued, unissued=unissued, ticks=after['ticks'],
                totals=dict(issued=len(issued), unissued=len(unissued),
                            shortfall=after['shortfall']))


def collect(db, scene, version, payload):
    voucher_id = payload['voucher_id']
    row = db.execute('SELECT * FROM vouchers WHERE scene=? AND voucher_id=?',
                     (scene, voucher_id)).fetchone()
    if row is None:
        raise Rejected('unknown voucher')
    if row['collected_version'] is not None:
        raise Rejected('voucher already collected')
    before = reconcile(db, scene, version)
    state = next((entry for entry in before['states']
                  if entry['voucher_id'] == voucher_id), None)
    if state is None or state['shortfall'] != '0':
        raise Rejected('voucher is not fully covered')
    db.execute('UPDATE vouchers SET collected_version=? WHERE scene=? AND voucher_id=?',
               (version, scene, voucher_id))
    after = reconcile(db, scene, version)
    state = next((entry for entry in after['states'] if entry['voucher_id'] == voucher_id), None)
    if state is None or state['shortfall'] != '0':
        raise Rejected('voucher is not fully covered')
    return dict(action='collect', status='COLLECTED', voucher_id=voucher_id,
                volume=state['volume'], support=state['support'],
                allocated=state['allocated'], shortfall=state['shortfall'],
                collected=True)
