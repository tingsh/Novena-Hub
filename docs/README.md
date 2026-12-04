# Novena Hub Documentation Authority

This index separates current source-of-truth material from historical records. Humans and coding models should start here instead of selecting a document by filename or modification date.

## Current project direction

- [Current project status](agent_context/skills/novena-project-status/references/project_status.md) — current phase, sprint goal, release gates and recent work.
- [CTO progress and market review (24 Oct 2026)](cto_progress_and_market_review_2026-10-24.md) — canary strategy and market thesis; use current project status for the later physical replay results.
- [CTO product progress review (18 Jul 2026)](cto_product_progress_review_2026-07-18.md) — earlier cross-repository assessment and historical blocker baseline.
- [Business plan](business_plan_2026-07-18.md) — current commercial and product strategy.
- [Physical Operations Platform roadmap](physical_operations_platform_roadmap_2026-08-11.md) — staged CTO/CPO roadmap from current narrow wedges to mature APJC physical operations platform.
- [Customer template sharing and review](product/customer_template_review.md) — private map consent, Novena qualification, publication and first-time setup fallback.
- [Template system v2](product/template_system_v2.md) — team library maps, paid setup-help requests, staff delivery and private-document release procedure.
- [Pilot launch checklist](20_customer_pilot_launch_checklist_2026-07-31.md) — controlled pilot gates and evidence requirements.
- [Product polish review (29 Oct 2026)](product_polish_review_2026-10-29.md) — current P1/P2/P3 disposition, local verification and remaining acceptance, with the original pre-fix backlog retained.

## Architecture and protocol

The current architecture and MQTT contract are maintained as repo-local skills because agents must load them before changing those areas:

- `novena-hub-architecture`
- `novena-telemetry-gateway-protocol`
- `novena-ui-product-design`
- `novena-product-strategy`

The Gateway repository's `ARCHITECTURE.md` is the current edge-runtime guide. Historical architecture brainstorms and the old bidirectional MQTT implementation specification are archived.

## Operations and deployment

- [DigitalOcean personal-trial deployment log (21 Nov 2026)](digitalocean_personal_trial_deployment_log_2026-11-21.md) — actual server setup, fixes, verification, and deferred work; see the guides below for procedures.
- [Production deployment plan](production_deployment_plan.md)
- [Production readiness kit](production_readiness_kit.md)
- [Backup and restore](production_backup_restore.md)
- [Cloudflare R2 backup and recovery trial](cloudflare_r2_backup_runbook.md)
- [Governed remote-control operations](governed_remote_control_operations.md)
- [Business Impact and ROI operations](business_impact_roi_operations.md)
- [Automated first-customer journey](automated_first_customer_journey.md)
- [Telemetry retention policy](telemetry_retention_policy.md)
- [Pilot readiness audit](pilot_readiness_audit.md) and [scorecard](pilot_readiness_scorecard.md)
- [Hardware replay runbook](hardware_replay_runbook_2026-07-09.md)
- [PM5340 document-backed replay qualification](pm5340_qualification.md) — exact seven-signal Modbus TCP fixture, OEM evidence and next CM4/public-Hub acceptance.
- [Factory-energy CM4 replay result (2026-10-08)](factory_energy_cm4_replay_2026-10-08.md) — observed end-to-end behavior, fixes and remaining gates.
- [Round 2 customer-browser and CM4 audit (21–27 Oct 2026)](round2_post_onboarding_platform_audit_2026-10-21.md) — factory, cold-room, facilities/HVAC, field recovery, bugs and unresolved port-502 risk.
- [Local MQTT Dynamic Security](local_mqtt_dynamic_security.md) — authenticated LAN setup, sudo installation, revocation tests and rollback.
- [Gateway support recovery](gateway_support_recovery.md) — customer and engineer release, offline physical reset, broker revocation, and new claim credentials.
- [Local development machine notes](local_development_machine_notes.md)

## External integrations

- [Amazon SES setup](amazon_ses_setup.md)
- [Email sender strategy](email_sender_strategy.md)
- [WhatsApp integration](whatsapp_integration_setup.md)
- [Stripe production checklist](stripe_production_checklist.md)

## Historical material

Everything under `archive/` is retained for institutional memory and Git history. It is not current implementation guidance. Archived files carry a warning and link back to this index.
