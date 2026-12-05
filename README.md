# HYROX monitor

Monitor singles or doubles entries and send Discord alerts with an unpaid reservation link. Finish checkout yourself. No payments, personal details or acceptance of terms are automated.

**Compatible Vivenu events only.** Other ticketing providers are unsupported. Some Vivenu configurations are also unsupported (including seating, time slots, tiered releases, relays and complex companion rules). Unsupported options are reported rather than guessed. This is an unofficial project.

## Start

Requires Python 3.10+. No runtime dependencies.

1. Copy `.env.example` to `.env` and add your Discord webhook. The user ID is optional.
2. Run `python3 monitor.py`.
3. Paste the event ticketing link, choose categories/dates, enter quantity and polling interval. **10–30 seconds is recommended**, subject to the provider's rules. Minimum: 10 seconds.

If an event page cannot be resolved, paste its direct `/checkout/…` link. Sold-out entries can be selected. Doubles quantities are teams: **1 team = 2 athlete tickets**. Select singles or doubles in one setup; quantity applies separately to each selected option.

Setup is saved locally. Future launches offer reuse. Use `python3 monitor.py --setup` to change it, or `python3 monitor.py --non-interactive` for unattended restarts. Keep the same working directory, or supply `--data-dir` and `--env-file`.

## Behaviour

- Reserves the full requested quantity when available, including on the first check.
- Each selected option can create its own hold, in priority order. A new restock can create another hold even while an earlier one is live. **Stop manually once you have your tickets.**
- Continuous stock does not create repeated holds. Ambiguous reservation requests are not retried; unsuccessful attempts impose at least a 15-minute cooldown.
- No startup test holds or example messages. The backend controls reservation expiry.
- Errors back off and respect rate limits. Availability and checkout are not guaranteed; webhook retries can occasionally duplicate notifications.

Keep `.env` and `.hyrox-monitor/` private. State includes secret checkout links and prevents duplicate attempts. Do not delete it to resolve an error. The old event-specific state is not imported; stop the old monitor and let existing holds expire before switching.

## Checks

`python3 monitor.py --check` reads saved inventory without reserving or notifying.

`python3 -m unittest discover -s tests -v` runs mocked tests without network access.

Before public use, validate compatible event configurations and check the ticket provider's automation terms and rate limits. Live cross-event reservations and Windows operation have not been verified. Rotate any webhook previously included in source code. No licence has been selected yet; choose one before distributing the project.
