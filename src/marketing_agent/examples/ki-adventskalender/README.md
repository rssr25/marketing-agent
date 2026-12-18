# KI-Adventskalender configuration

1. `cp .env.example .env` and fill in the values you have (at least `MA_SECRET_KEY`, `ANTHROPIC_API_KEY`
   and `MA_ADMIN_PASSWORD_HASH` from `marketing-agent hash-password`).
2. Clone the antialgorithm style skill and pin it:
   `git clone https://github.com/mankidev/antialgorithm skills/antialgorithm`
3. Fill the "fill in" fields in `knowledge/facts.yaml`.
4. `marketing-agent -c config.yaml doctor`, then `marketing-agent -c config.yaml db upgrade`.
5. `marketing-agent -c config.yaml serve` and open http://localhost:8000.

All channels start in dry-run mode (`type: console`). Switch them one at a time.
