CREATE TABLE IF NOT EXISTS scenes (
  scene TEXT PRIMARY KEY, mode TEXT NOT NULL CHECK(mode IN ('joint','regulate','odorize','custody')),
  model_version INTEGER NOT NULL, version INTEGER NOT NULL, next_tick INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
  scene TEXT NOT NULL REFERENCES scenes(scene), event TEXT NOT NULL, version INTEGER NOT NULL,
  command TEXT NOT NULL, payload TEXT NOT NULL, receipt TEXT NOT NULL,
  PRIMARY KEY(scene,event), UNIQUE(scene,version)
);
CREATE TABLE IF NOT EXISTS branches (
  scene TEXT NOT NULL REFERENCES scenes(scene), branch TEXT NOT NULL,
  config TEXT NOT NULL, state TEXT NOT NULL, PRIMARY KEY(scene,branch)
);
CREATE TABLE IF NOT EXISTS regulation (
  scene TEXT NOT NULL REFERENCES scenes(scene), tick INTEGER NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY(scene,tick)
);
CREATE TABLE IF NOT EXISTS branch_steps (
  scene TEXT NOT NULL, tick INTEGER NOT NULL, branch TEXT NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY(scene,tick,branch), FOREIGN KEY(scene,tick) REFERENCES regulation(scene,tick),
  FOREIGN KEY(scene,branch) REFERENCES branches(scene,branch)
);
CREATE TABLE IF NOT EXISTS pumps (
  scene TEXT PRIMARY KEY REFERENCES scenes(scene), data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retention (
  scene TEXT PRIMARY KEY REFERENCES scenes(scene), mass TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS odor_steps (
  scene TEXT NOT NULL REFERENCES scenes(scene), tick INTEGER NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY(scene,tick)
);
CREATE TABLE IF NOT EXISTS meters (
  scene TEXT PRIMARY KEY REFERENCES scenes(scene), config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_evidence (
  scene TEXT NOT NULL REFERENCES meters(scene), tick INTEGER NOT NULL, joint_tick INTEGER,
  data TEXT NOT NULL, PRIMARY KEY(scene,tick),
  FOREIGN KEY(scene,joint_tick) REFERENCES regulation(scene,tick),
  FOREIGN KEY(scene,joint_tick) REFERENCES odor_steps(scene,tick),
  CHECK(joint_tick IS NULL OR joint_tick=tick)
);
CREATE TABLE IF NOT EXISTS readings (
  scene TEXT NOT NULL, tick INTEGER NOT NULL, reading_revision INTEGER NOT NULL,
  version INTEGER NOT NULL, raw TEXT NOT NULL, reason TEXT NOT NULL,
  PRIMARY KEY(scene,tick,reading_revision),
  FOREIGN KEY(scene,tick) REFERENCES delivery_evidence(scene,tick)
);
CREATE TABLE IF NOT EXISTS qualifications (
  scene TEXT NOT NULL, tick INTEGER NOT NULL, reading_revision INTEGER NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY(scene,tick,reading_revision),
  FOREIGN KEY(scene,tick,reading_revision) REFERENCES readings(scene,tick,reading_revision)
);
CREATE TABLE IF NOT EXISTS adjustments (
  scene TEXT NOT NULL, tick INTEGER NOT NULL, reading_revision INTEGER NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY(scene,tick,reading_revision),
  FOREIGN KEY(scene,tick,reading_revision) REFERENCES qualifications(scene,tick,reading_revision)
);
CREATE TABLE IF NOT EXISTS contracts (
  scene TEXT NOT NULL REFERENCES scenes(scene), contract_id TEXT NOT NULL,
  first_tick INTEGER NOT NULL, last_tick INTEGER NOT NULL, volume TEXT NOT NULL,
  registered_version INTEGER NOT NULL, issued_version INTEGER, voucher_id TEXT,
  PRIMARY KEY(scene,contract_id)
);
CREATE TABLE IF NOT EXISTS vouchers (
  scene TEXT NOT NULL REFERENCES scenes(scene), voucher_id TEXT NOT NULL,
  contract_id TEXT NOT NULL, volume TEXT NOT NULL,
  issued_version INTEGER NOT NULL, collected_version INTEGER,
  PRIMARY KEY(scene,voucher_id),
  FOREIGN KEY(scene,contract_id) REFERENCES contracts(scene,contract_id)
);
CREATE TABLE IF NOT EXISTS voucher_states (
  scene TEXT NOT NULL, voucher_id TEXT NOT NULL, version INTEGER NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY(scene,voucher_id,version),
  FOREIGN KEY(scene,voucher_id) REFERENCES vouchers(scene,voucher_id)
);
CREATE TABLE IF NOT EXISTS contract_requests (
  scene TEXT NOT NULL REFERENCES scenes(scene), request_key TEXT NOT NULL,
  version INTEGER NOT NULL, command TEXT NOT NULL,
  payload TEXT NOT NULL, receipt TEXT NOT NULL,
  PRIMARY KEY(scene,request_key)
);
