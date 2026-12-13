-- Sample data for the three invented projects. Inserts only, so it is safe to run again.
-- The per-project tables are created by db.new_project() before this file is loaded.

-- ---------------------------------------------------------------- bakery
INSERT OR IGNORE INTO bakery_decisions (id, ts, decision, rationale, outcome, outcome_date, supersedes_id) VALUES
 (1, '2026-08-14T09:00:00', 'Stop selling gluten-free muffins.',
     'They sold two a day, and the shared oven made allergen cross-contact hard to manage.', NULL, NULL, NULL),
 (2, '2026-09-05T09:00:00', 'Switch the sourdough to a 24-hour cold ferment in the walk-in fridge.',
     'Better flavour, and the bake schedule no longer depends on one early shift.',
     'Loaves kept better and the Saturday sell-out moved later; flavour complaints dropped to none.', '2026-11-10', NULL),
 (3, '2026-09-18T19:00:00', 'Repair the deck oven instead of buying a second one.',
     'A second oven would not fit in the room and the repair costs a fraction of a new one.',
     'The repair has held for three months. Revisit if the thermostat fails again.', '2026-12-05', NULL),
 (4, '2026-10-02T09:00:00', 'Move wholesale deliveries to Tuesday and Friday mornings.',
     'Two drops instead of five cut van trips, and both cafes agreed to the new days.', NULL, NULL, NULL),
 (5, '2026-11-20T19:00:00', 'Print an allergen card for every product on the counter and review the cards every quarter.',
     'A customer asked about nuts and the answer took two minutes.', NULL, NULL, NULL);

INSERT OR IGNORE INTO bakery_tasks (id, title, status, due, source, source_id, notes, created_at, updated_at, done_at) VALUES
 (1, 'Order six more proofing baskets', 'next', '2026-12-20', 'manual', NULL, 'The old ones are cracking at the rim.', '2026-11-18T08:00:00', NULL, NULL),
 (2, 'Update the allergen sign by the till', 'open', NULL, 'manual', NULL, NULL, '2026-10-20T08:00:00', NULL, NULL),
 (3, 'Ask the flour supplier about a bulk price for 25 kg bags', 'open', NULL, 'manual', NULL, NULL, '2026-12-01T08:00:00', NULL, NULL),
 (4, 'Descale the steam injector on the deck oven', 'someday', NULL, 'manual', NULL, 'Quarterly job; do it in the January quiet week.', '2026-09-30T08:00:00', NULL, NULL),
 (5, 'Write down the cold ferment timings for the weekend crew', 'done', NULL, 'manual', NULL, NULL, '2026-09-06T08:00:00', '2026-09-09T08:00:00', '2026-09-09T08:00:00');

INSERT OR IGNORE INTO bakery_metrics (id, ts, name, value, unit) VALUES
 (1, '2026-11-30T20:00:00', 'loaves_sold_per_day', 142, 'loaves'),
 (2, '2026-12-07T20:00:00', 'loaves_sold_per_day', 151, 'loaves');
INSERT OR IGNORE INTO bakery_runs (id, ts, job, status, detail) VALUES
 (1, '2026-12-12T22:50:00', 'harvest', 'ok', 'earlier sample run');

-- ---------------------------------------------------------------- bike shop
INSERT OR IGNORE INTO bike_shop_decisions (id, ts, decision, rationale, outcome, outcome_date, supersedes_id) VALUES
 (1, '2026-09-10T09:00:00', 'Charge a flat price for a standard tune-up.',
     'Quotes took longer than the work, and customers liked knowing the cost before they booked.',
     'More tune-ups are booked ahead and the Saturday queue is shorter. The price needed a small rise in November.', '2026-11-12', NULL),
 (2, '2026-08-20T09:00:00', 'Stock inner tubes in the three most common sizes only.',
     'Rare sizes sat on the shelf for a year and a special order arrives in two days.', NULL, NULL, NULL),
 (3, '2026-10-15T09:00:00', 'Open for walk-ins on Saturday mornings only; weekdays by booking.',
     'Weekday walk-ins interrupted repairs in progress.', NULL, NULL, NULL),
 (4, '2026-11-03T19:00:00', 'Do not repair e-bike batteries; refer customers to the maker.',
     'There is no safe way to test or store them, and the fire risk is not worth it.', NULL, NULL, NULL);

INSERT OR IGNORE INTO bike_shop_tasks (id, title, status, due, source, source_id, notes, created_at, updated_at, done_at) VALUES
 (1, 'Order brake pads for the three most common brake types', 'next', '2026-12-18', 'manual', NULL, NULL, '2026-12-02T08:00:00', NULL, NULL),
 (2, 'Clean and relabel the parts drawers', 'open', NULL, 'manual', NULL, NULL, '2026-10-01T08:00:00', NULL, NULL),
 (3, 'Print the new flat-price tune-up sign', 'open', NULL, 'manual', NULL, NULL, '2026-12-05T08:00:00', NULL, NULL),
 (4, 'Train the Saturday helper on wheel truing', 'someday', NULL, 'manual', NULL, NULL, '2026-10-20T08:00:00', NULL, NULL),
 (5, 'Replace the workshop floor mats', 'done', NULL, 'manual', NULL, NULL, '2026-09-15T08:00:00', '2026-09-22T08:00:00', '2026-09-22T08:00:00');
INSERT OR IGNORE INTO bike_shop_metrics (id, ts, name, value, unit) VALUES
 (1, '2026-11-30T18:00:00', 'tune_ups_per_week', 18, 'jobs'),
 (2, '2026-12-07T18:00:00', 'tune_ups_per_week', 21, 'jobs');
INSERT OR IGNORE INTO bike_shop_runs (id, ts, job, status, detail) VALUES
 (1, '2026-12-12T22:50:00', 'harvest', 'ok', 'earlier sample run');

-- ---------------------------------------------------------------- garden
INSERT OR IGNORE INTO garden_decisions (id, ts, decision, rationale, outcome, outcome_date, supersedes_id) VALUES
 (1, '2026-09-02T09:00:00', 'Give out new plots by a yearly lottery instead of first come, first served.',
     'People who queued early kept getting the best sunny beds, and the lottery is seen as fairer.',
     'Fewer complaints at the spring meeting; two members asked for a priority list for older members.', '2026-11-30', NULL),
 (2, '2026-08-25T09:00:00', 'Keep the shed key with the committee chair and never write a lock code in a shared place.',
     'A code posted in the group chat was copied into a message to a stranger.', NULL, NULL, NULL),
 (3, '2026-10-12T19:00:00', 'Fill the water barrels by the Saturday rota and allow the hose for seedlings only in summer.',
     'Hose use doubled the water bill in July.', NULL, NULL, NULL),
 (4, '2026-11-08T19:00:00', 'Compost bins take plant waste only: no cooked food, no meat, no bread.',
     'Rats were seen near the bins in October.', 'No rat sightings since the signs went up.', '2026-12-08', NULL);

INSERT OR IGNORE INTO garden_tasks (id, title, status, due, source, source_id, notes, created_at, updated_at, done_at) VALUES
 (1, 'Order a new lid for compost bin two', 'next', '2026-12-22', 'manual', NULL, NULL, '2026-11-09T08:00:00', NULL, NULL),
 (2, 'Collect the annual plot fees', 'open', NULL, 'manual', NULL, NULL, '2026-10-05T08:00:00', NULL, NULL),
 (3, 'Repaint the plot numbers', 'open', NULL, 'manual', NULL, NULL, '2026-11-30T08:00:00', NULL, NULL),
 (4, 'Ask the council about a second water tap', 'someday', NULL, 'manual', NULL, NULL, '2026-10-13T08:00:00', NULL, NULL),
 (5, 'Send the winter work-party dates', 'done', NULL, 'manual', NULL, NULL, '2026-11-01T08:00:00', '2026-11-04T08:00:00', '2026-11-04T08:00:00');
INSERT OR IGNORE INTO garden_metrics (id, ts, name, value, unit) VALUES
 (1, '2026-11-30T12:00:00', 'plots_in_use', 30, 'plots');
INSERT OR IGNORE INTO garden_runs (id, ts, job, status, detail) VALUES
 (1, '2026-12-12T22:50:00', 'harvest', 'ok', 'earlier sample run');

-- ---------------------------------------------------------------- shared tables
INSERT OR IGNORE INTO shared_decisions (id, ts, project, decision, rationale, outcome, outcome_date, supersedes_id) VALUES
 (1, '2026-08-01T09:00:00', NULL, 'Keep every project in one SQLite file and one vector store, filtered by project.',
     'One place to back up and one place to search; the project column keeps the topics apart.',
     'Works well for three projects. Revisit if one project grows much larger than the others.', '2026-12-01', NULL),
 (2, '2026-08-01T09:30:00', NULL, 'Run every nightly job in UTC and register its expected schedule in job_schedule.',
     'One clock for the whole system, and a missed run can be detected by comparing against the schedule.', NULL, NULL, NULL);

INSERT OR IGNORE INTO changelog (id, ts, project, kind, summary, detail) VALUES
 (1, '2026-09-06T09:00:00', 'bakery', 'change', 'Moved the sourdough to a cold ferment', 'The walk-in fridge now holds the dough overnight; bake times on the oven notes were updated.'),
 (2, '2026-10-03T09:00:00', 'bakery', 'change', 'Changed wholesale delivery days', 'Tuesday and Friday mornings replace the five-day schedule.'),
 (3, '2026-11-04T09:00:00', 'bike_shop', 'change', 'Added the e-bike battery referral line to the booking page', 'Customers with a battery problem are sent to the maker.'),
 (4, '2026-11-09T09:00:00', 'garden', 'change', 'Put up plant-waste-only signs on the compost bins', 'Three signs, one on each bin.');

INSERT OR IGNORE INTO job_schedule (job, cron, grace_minutes, description, enabled) VALUES
 ('harvest',         '30 22 * * *', 60,  'Summarise the day''s chats into chat_log and tasks', 1),
 ('chat_embed',      '0 23 * * *',  30,  'Embed new or changed chat sessions', 1),
 ('projectsync',     '30 23 * * *', 30,  'Sync project memory files and write the digests', 1),
 ('memsync',         '30 0 * * *',  30,  'Embed auto-memory files and write the manifest', 1),
 ('doc_ingest',      '0 2 * * *',   60,  'Sync the document folder or Paperless-ngx', 1),
 ('hygiene',         '0 6 1 * *',   120, 'Monthly report-only hygiene check', 1),
 ('heartbeat_check', '0 * * * *',   10,  'Hourly check that every job ran', 1);
