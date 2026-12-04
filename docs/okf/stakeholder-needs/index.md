---
type: "Index"
title: "stakeholder-needs"
description: "tier index"
tags: []
resource: "generated"
---
> **GENERATED — a reference copy, not the source of truth.** Derived from docs/requirements/stakeholder-needs.toml by scripts/gen_okf.py; edit the registry/doc, then rerun it (docs/process.toml [checks] okf_export = false silences the layer).

# stakeholder-needs — index

| id | summary |
|---|---|
| [SN-001](SN-001.md) | Flash a USB, boot the headless hub box, and the whole core stack comes up on its own with… |
| [SN-002](SN-002.md) | The box is the LAN's DNS + reverse proxy with valid TLS at home and away (split-horizon),… |
| [SN-003](SN-003.md) | The tracker (NagLight) is multi-user and gated by Google sign-in; only allow-listed accou… |
| [SN-004](SN-004.md) | The Owner's single-user admin tools (Actual Budget, the DNS console, Uptime-Kuma, Dozzle,… |
| [SN-005](SN-005.md) | The headless box is fully manageable over the LAN — navigate, read logs, accept updates, … |
| [SN-006](SN-006.md) | Auxiliary LAN-only observability — uptime checks, container log viewing, optional local p… |
| [SN-007](SN-007.md) | The repo is public-facing: no real secret, password, hash, personal email, LAN detail, or… |
| [SN-008](SN-008.md) | Validation is honest about what was and was not exercised: every claim names the tier tha… |
| [SN-009](SN-009.md) | The always-on box can host additional opt-in services — photo backup, media/music/podcast… |
| [SN-010](SN-010.md) | The box's OWN service state — finances (Actual), tracker data, DNS config, TLS certs — su… |
| [SN-011](SN-011.md) | The daily Finance-Auditor pipeline runs on this box against Actual and the tracker, enabl… |
| [SN-012](SN-012.md) | An opt-in, off-by-default light remote desktop (RDP) on the box, solely so GUI-only vendo… |
| [SN-013](SN-013.md) | An office wall panel — a second image from this same pipeline — that shows the Owner's Na… |
| [SN-014](SN-014.md) | Feed one combined file-share/whole-library-backup health item to NagLight instead of expo… |
| [SN-015](SN-015.md) | Ratified 2026-09-09. The wall-panel image should drive the display from occupancy, not on… |
| [SN-016](SN-016.md) | Amended 2026-09-12 and 2026-10-11 — see the notes below the table. Ratified 2026-09-09. T… |
| [SN-017](SN-017.md) | Provisional implementation contract, pending physical audio acceptance. The wall image sh… |
| [SN-018](SN-018.md) | Ratified 2026-09-10. Door motion may present a five-second public preview only while the … |
| [SN-019](SN-019.md) | Ratified 2026-09-12. The wall panel should be a Bluetooth speaker: a phone or work laptop… |
| [SN-020](SN-020.md) | Ratified 2026-09-13. Use the physically proven LCUS-2 USB dual-relay board as the amplifi… |
| [SN-021](SN-021.md) | Owner 2026-09-14, plan items J, S and Q. Selecting the panel's output Mute must also mute… |
| [SN-022](SN-022.md) | Measured 2026-09-16. A completed panel-volume request must leave an honest service-health… |
| [SN-023](SN-023.md) | Measured 2026-09-16. Weekly filesystem trim must preserve SSD maintenance without turning… |
| [SN-024](SN-024.md) | Measured 2026-09-16. The wall image and the packaged shell must jointly make H.265 frame … |
| [SN-025](SN-025.md) | Measured 2026-09-15 and confirmed 2026-09-16. The desktop S/PDIF forwarder must recover f… |
| [SN-026](SN-026.md) | Measured 2026-09-16. The panel's audio path and amplifier actuation must recover autonomo… |
| [SN-027](SN-027.md) | Measured 2026-09-16. Deploying the wall image must not be refused merely because the remo… |
| [SN-041](SN-041.md) | Ruled 2026-09-17. The wall panel should visualize the merged output bus in both Speaker a… |
| [SN-042](SN-042.md) | Measured 2026-09-18. The Owner should be able to reach the hub, and the LAN hosts behind … |
| [SN-043](SN-043.md) | The Owner should have one endpoint that every LLM consumer points at — hub services, the … |
| [SN-044](SN-044.md) | The Owner should be able to use the dev PC's GPU for local inference without leaving that… |
| [SN-045](SN-045.md) | The Owner should be able to reach the dev PC's desktop and its sign-in screen from away, … |
| [SN-046](SN-046.md) | Ruled 2026-10-05 (Owner D1-D11; D11, quarantine of a service killed twice in an hour, acc… |
| [SN-047](SN-047.md) | Ruled 2026-10-11 (Owner). The deployers should package or pull everything an enabled serv… |
| [SN-048](SN-048.md) | Source: Owner 2026-10-21. Specified 2026-10-22 as SR-085..SR-091 (HomeHub IMPLEMENTATION_… |
| [SN-049](SN-049.md) | Ruled by the Owner 2026-10-22 (OfficeWallNaglight WSN-098). A single press of the wall pa… |
| [SN-050](SN-050.md) | Source: Owner 2026-10-22 (HomeHub IMPLEMENTATION_PLAN_2026-10-22 W4; new-targets plan sec… |
| [SN-051](SN-051.md) | Source: Owner 2026-10-22 (HomeHub IMPLEMENTATION_PLAN_2026-10-22 W8c: deploy OtterTube; c… |
| [SN-052](SN-052.md) | Source: Owner 2026-11-01, after the weekly unattended upgrade killed a GParted move of th… |
| [SN-053](SN-053.md) | Source: the Owner 2026-11-01: "Can I create a usb that deploys the entire OtterTube appli… |
| [SN-055](SN-055.md) | Source: the Owner 2026-11-09, by EntertainmentPC docs/plans/homehub-living-room-presence-… |
| [SN-056](SN-056.md) | Source: the Owner 2026-11-11: "For the HomeHub, start to prepare the listening service if… |
| [SN-057](SN-057.md) | Source: the Owner 2026-11-11 (HomeHub open-items A89): "the bigger piece is to be able to… |
