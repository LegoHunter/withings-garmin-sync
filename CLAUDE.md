# withings-garmin-sync

The full design for this project is in `docs/DESIGN.md`. Read it completely before writing any code.

- Build in the milestone order in section 18, with tests passing and one commit per milestone.
- Before coding against Withings or `garminconnect`, check the live docs and the installed library source (Appendix A). Where they differ from the design, follow the real API and note the difference in README.md.
- Never commit secrets. `deploy/secret.yaml` and anything under `/data` stay out of git.
- Unit tests must not make network calls.
