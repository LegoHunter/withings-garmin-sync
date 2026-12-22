# withings-garmin-sync

The full design for this project is in `docs/DESIGN.md`. Read it completely before writing any code.

- Build in the milestone order in section 18, with tests passing and one commit per milestone.
- Before coding against Withings or `garminconnect`, check the live docs and the installed library source (Appendix A). Where they differ from the design, follow the real API and note the difference in README.md.
- Never commit secrets. `deploy/secret.yaml` and anything under `/data` stay out of git.
- Unit tests must not make network calls.
- All API tokens and secrets come from Infisical through External Secrets Operator, both already installed and running in the cluster. Deploy `ExternalSecret` resources that produce the Kubernetes Secret the workload reads; do not ship a hand-filled `Secret` manifest. This overrides the `secret.example.yaml` approach in DESIGN.md §14.1 and §15; record the difference in README.md. This covers static credentials only (Withings client ID and secret, healthcheck URL). The rotating Withings tokens and the Garmin session tokens stay on the PVC as designed.
