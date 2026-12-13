# Bike-repair shop: project memory

A one-room bike-repair shop with two stands, a parts wall and a small waiting bench.
Everything here is invented sample data.

## Current state
- Standard tune-ups have a flat price and are booked in advance.
- Walk-ins are welcome on Saturday mornings only; weekdays are by booking.
- Inner tubes are stocked in three sizes. Anything else is ordered and arrives in two days.
- The shop does not repair e-bike batteries (see the decision log).

## Roles
- Owner: sets prices, orders parts, handles warranty questions.
- Saturday helper: books walk-ins and sweeps the floor, does not touch brakes without sign-off.

## Where secrets live
The till PIN and the wholesaler login are in the owner's password manager. They are not written here.

## Lessons
See LESSONS_LEARNED.md.
