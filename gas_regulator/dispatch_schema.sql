CREATE TABLE IF NOT EXISTS dispatches (
  event TEXT PRIMARY KEY, hub_scene TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('DELIVERED','RETURNED')),
  policy TEXT NOT NULL CHECK(policy IN ('coverage','concentrate')),
  version INTEGER NOT NULL, payload TEXT NOT NULL, receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dispatch_entries (
  event TEXT NOT NULL REFERENCES dispatches(event), ordinal INTEGER NOT NULL,
  scene TEXT NOT NULL, scene_event TEXT NOT NULL, command TEXT NOT NULL,
  version INTEGER NOT NULL, tick INTEGER, accepted TEXT,
  PRIMARY KEY(event,ordinal), UNIQUE(scene,scene_event)
);
