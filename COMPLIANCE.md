# Compliance notes

Status: December 2026. This is engineering guidance, not legal advice.
Retention periods in section 4 were checked against the consolidated
text of Regulation (EU) 2023/1230 on EUR-Lex (CELEX 02023R1230-20260727,
including corrigenda L 169/35 and L 2025/90297). Check again before you
rely on them.

## 1. What agent-interlock is, and what it is not

agent-interlock is a **deterministic gate between an AI agent and the
machine's existing control system**. It decides whether a tool call the
agent asks for is passed on, and records why.

It is **not a safety component** in the sense of Regulation (EU)
2023/1230, has no Performance Level (ISO 13849-1) or SIL (IEC 62061), and
must not be sold, configured or documented as one. Protection of people
stays with the machine's safety-related control system.

| Layer | Job | Who provides it |
|---|---|---|
| **2. Safety-related control** | Protect people: E-stop circuit, guards, light curtains, safe zones and speeds (SLP/SLS), STO. Rated to ISO 13849 / IEC 62061. | Machine or robot manufacturer, integrator |
| **1. agent-interlock** | Keep the agent inside the operating limits the machine was assessed for: reject out-of-envelope, nonsensical or unapproved commands before they reach the controller; human approval (HOLD); lockout of a misbehaving agent; record every decision. | You, in front of the agent |

Layer 1 reduces how often layer 2 has to act. It never replaces it, and
layer 2 must be dimensioned as if layer 1 did not exist.

## 2. Where it helps: adding an agent to an existing machine

A modification that affects safety can make the person who carries it out
the manufacturer of the modified machine (Regulation (EU) 2023/1230,
Art. 3(16) "substantial modification" and Art. 18). Purely digital
changes count too, including changes to control software.

agent-interlock can support, not decide, the risk assessment argument
that connecting an agent does **not** change the machine's assessed
limits:

* The agent only reaches the controller through declared tools with
  declared ranges (`params`, `keepout`, `rate`), so it cannot request
  anything the existing operator interface could not.
* Commands that change behaviour (programs, configuration) need a named
  human (`require_approval`).
* The safety-related control system is untouched: the gate sits upstream
  of it, and an E-stop or trip from the cell blocks all actuation.
* The policy file and its hash are part of the technical record (see 4).

Whether a modification is substantial is decided per machine in the risk
assessment. If the agent can bypass the gate (another network path to the
controller, a second credential), the argument does not hold.

## 3. Path check: a plausibility layer

`[tools.X.path]` tests the straight segment from the current pose (and
from a recently allowed target that may still be under way) against the
keep-out boxes. Limits, by design:

* A joint move (MoveJ) sweeps an arc in Cartesian space; a straight line
  says little about it. `motion = "joint"` therefore requires an explicit
  `margin`, and still is not coverage.
* Only the point the pose describes (usually the TCP) is checked. The
  elbow, other links, tools and workpieces are not modelled.
* The pose is a snapshot. `max_pose_age_s` and `inflight_s` narrow the
  race between reading the pose and the command arriving; they do not
  close it.

Call it "path plausibility check" in your documentation. Do not cite it as
the means to keep the machine inside its movement space under Annex III
1.2.1. Safe zones belong in the robot's safety controller.

**Live signals and the fault analysis.** `[[tools.X.require]]` with two
signals is a plausibility check with a second signal. Do not call it a
two-channel structure or derive a category or Performance Level from it: the
gateway, its operating system and the network in between are ordinary single
components. The report of `interlock faults` can go into the technical file as
a record of what the gate was tested against. It is not an FMEA and does not
replace the risk assessment. Preventing unexpected start-up (ISO 14118) stays
with the machine.

## 3a. Mobile robots (ROS 2 adapter)

For driverless industrial trucks and AMRs, personnel protection is the
safety-rated scanner fields and the stop function of the vehicle
controller (ISO 3691-4). For a robot arm under ROS 2 it stays with the
robot's safety controller (ISO 10218-1/-2:2025). The ROS 2 adapter only
keeps the agent's velocity commands and navigation goals inside the
envelope from the risk assessment:

* Its stop is a command for zero velocity sent through the normal drive
  controller (comparable to a controlled stop, not to STO). It is not a
  stop function in the sense of ISO 13850 or IEC 60204-1 and must not be
  documented as one.
* It refuses out-of-range commands; it never clamps them. Speed limiting
  that protects people (e.g. reduced speed near the scanner warning field)
  belongs to the vehicle's safety controller.
* Its guarantee depends on the agent having no other path to `/cmd_vel`
  or the action servers. Enforce that with SROS2 access control and
  record it in the risk assessment.

## 4. Records

These obligations attach to the machine and its **safety-related control
system** (layer 2). agent-interlock records are supplementary evidence for
the agent path in front of it; they do not discharge layer 2's own
recording duties.

| Provision (Annex III) | What it requires | Period | What agent-interlock records |
|---|---|---|---|
| 1.1.9 | Evidence of legitimate or illegitimate intervention in safety-relevant software or its configuration | none stated | Every policy load (`start`) and reload (`policy_reload`) with SHA-256, the gateway version, who reloaded (or `SIGHUP`) |
| 1.2.1 para. 2 (f) | Tracing log of data generated in connection with an intervention, and of safety software versions uploaded after placing on the market or putting into service | **5 years** after the upload | Same records as 1.1.9; export with `--profile 5y` |
| 1.2.1 para. 3 (b) | Additionally, for fully or partially self-evolving behaviour: recording of the safety-related decision-making process | **1 year** after collection | Every decision with verdict, rule, reason, arguments, operator; export with `--profile 1y` |

Wording, German version (consolidated text):

> 1.2.1 Abs. 2 lit. f: „[…] das Rückverfolgungsprotokoll der Daten, das
> im Zusammenhang mit einem Eingreifen generiert wurden, und der Versionen
> der Sicherheitssoftware, die nach dem Inverkehrbringen oder der
> Inbetriebnahme der Maschine oder des dazugehörigen Produkts hochgeladen
> wurden, bis zu fünf Jahre nach dem Hochladen ausschließlich für den
> Nachweis der Konformität der Maschine oder des dazugehörigen Produkts
> mit diesem Anhang auf begründete Anforderung einer zuständigen
> nationalen Behörde zugänglich ist."

> 1.2.1 Abs. 3 lit. b: „[…] die Aufzeichnung von Daten über den
> sicherheitsrelevanten Entscheidungsprozess für softwaregestützte
> Sicherheitssysteme zur Gewährleistung der Sicherheitsfunktion,
> einschließlich der Sicherheitsbauteile, nach dem Inverkehrbringen oder
> der Inbetriebnahme der Maschine oder des dazugehörigen Produkts
> aktiviert ist und diese Daten für ein Jahr nach ihrer Aufzeichnung
> ausschließlich für den Nachweis der Konformität der Maschine oder des
> dazugehörigen Produkts mit diesem Anhang auf begründetes Verlangen einer
> zuständigen nationalen Behörde gespeichert werden;"

Three details:

* **DE vs. EN.** The German text says „bis zu fünf Jahre", the English
  "for five years after such upload"; the corrigenda did not change this.
  Common practice (and the DGUV Test FAQ) reads it as a full five years,
  which is what `--profile 5y` keeps.
* **Purpose limitation in the law itself.** Both provisions limit the
  records to demonstrating conformity on a reasoned request of a
  competent national authority. That supports a works agreement that
  rules out any other use (template in section 5).
* **Storage location.** The regulation prescribes none (DGUV Test FAQ on
  1.2.1 (f)), so an export to external write-once storage (local WORM,
  S3 Object Lock, MinIO on site) is permissible.

Whether an agent built on a frozen (non-learning) model counts as
"self-evolving behaviour" (and so needs the 1-year decision record) is an
open question. Decide it in the risk assessment; recording every decision
costs little either way.

**How records are kept**

* Hash-chained JSONL (`audit.jsonl`): editing a line, or deleting one from
  the start or the middle, breaks the chain (`interlock verify-audit`).
  Cutting off the *last* lines does not: the file alone cannot show that
  something came after them. Export regularly (below), then the last hash
  is on record elsewhere. Tamper-evident, not tamper-proof.
* `interlock audit-export LOG --out DIR --profile 1y|5y`: verifies the
  chain and writes a read-only segment plus manifest (SHA-256, first and
  last record, versions, policy hashes, `retain_until`). Successive
  exports chain together (`--since-manifest`); `interlock verify-export`
  checks a segment on its own.
* `--s3 s3://bucket/prefix --s3-endpoint https://...`: uploads with S3
  Object Lock in COMPLIANCE mode until `retain_until`. The bucket must
  have Object Lock enabled; the export refuses one without it. Keep the
  store on the plant network if records must not leave the site.
* Local files set to read-only stop accidents, not an administrator. For
  write-once storage you need WORM-capable storage.

## 5. Data protection and works council

Operator identities in the log (approvals, resets, releases, reloads)
identify employees. In Germany, a technical system able to monitor
employee behaviour or performance is subject to co-determination
(§ 87 (1) no. 6 BetrVG).

* Set `INTERLOCK_OPERATOR_KEY_FILE` to a key file (≥ 16 bytes) and every
  operator is stored as `op-` + HMAC-SHA256 (16 hex digits). Names reach
  neither the log, the decision reasons nor the latch file. The start
  record holds the key's fingerprint, not the key.
* Re-identification needs the key: `interlock operator-id "Name"` prints
  that person's id. Who holds the key and when it may be used is for the
  works agreement to decide.
* Alternatively use role or shift ids (`shift-B-lead`) as operator names
  and keep no mapping at all.

Template clauses for a works agreement (German, to adapt with your works
council and data protection officer):

> **Zweck.** Das Protokoll dient ausschließlich dem Nachweis der
> Konformität der Maschine gegenüber einer zuständigen nationalen Behörde
> auf deren begründetes Verlangen (Verordnung (EU) 2023/1230, Anhang III
> Nr. 1.2.1 Abs. 2 lit. f und Abs. 3 lit. b) sowie der Fehleranalyse nach
> Störungen und Unfällen. Eine Leistungs- oder Verhaltenskontrolle der
> Beschäftigten findet nicht statt.
>
> **Daten.** Protokolliert werden Zeitpunkt, Werkzeug, Parameter und
> Entscheidung jedes Agentenbefehls sowie bei Freigaben, Quittierungen
> und Policy-Änderungen eine pseudonyme Kennung der handelnden Person.
>
> **Pseudonymisierung.** Kennungen werden mit einem Schlüssel
> pseudonymisiert. Der Schlüssel wird von [Betriebsrat / Datenschutz]
> verwahrt. Eine Aufdeckung ist nur bei [Arbeitsunfall, behördlicher
> Anforderung, …] und nur im Vier-Augen-Prinzip mit [Betriebsrat]
> zulässig; jede Aufdeckung wird dokumentiert.
>
> **Aufbewahrung.** Entscheidungsdaten 1 Jahr ab Aufzeichnung,
> Eingriffs- und Versionsprotokolle 5 Jahre ab dem Hochladen, danach
> Löschung.
> Exporte werden schreibgeschützt am Standort [Ort] gespeichert.
>
> **Zugriff.** Lesezugriff haben [Rollen]. Auswertungen über einzelne
> Personen sind ausgeschlossen.

## 6. Standards status

| Item | Status (Dec 2026) | Use |
|---|---|---|
| Regulation (EU) 2023/1230 | Applies from 20 January 2027 | Legal basis |
| EN 50742 (machinery, protection against corruption) | Ratified 13 Nov 2026, published 20 Nov 2026 per CENELEC tracker reports; **not harmonised, not listed in the Official Journal** | State of the art in the technical file; gives no presumption of conformity yet. Its SRSL levels are known to us only from the March 2026 draft. |
| ISO 13849-1 / IEC 62061 | Harmonised | Apply to layer 2. agent-interlock claims no PL or SIL. |
| Annex I Part A (notified body for ML-based safety components with self-evolving behaviour) | n/a | agent-interlock is deterministic and not a safety component; if you configure or sell it as one, you take on manufacturer obligations for it. |

## Sources

* Regulation (EU) 2023/1230, EUR-Lex: <https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32023R1230>;
  consolidated version 27 July 2026: <https://eur-lex.europa.eu/legal-content/DE/TXT/?uri=CELEX:02023R1230-20260727>
* DGUV Test, FAQ on the Machinery Regulation (Annex III 1.2.1)
* Annex III summaries: [Cenitia](https://cenitia.com/library/machinery-regulation-transition),
  [sorena.io](https://www.sorena.io/artifacts/eu/machinery-regulation/software-and-cybersecurity-considerations)
* Substantial modification and retrofit: [Ebner Stolz](https://www.ebnerstolz.de/de/unser-angebot/leistungen/rechtsberatung/produktsicherheit-und-produkthaftung/retrofit-refurbishment-second-life-maschinen-113696.html)
* EN 50742: [legacymind](https://www.legacymind.de/wissen/en-50742),
  [Certean](https://certean.com/signals/en-507422026-on-machinery-cyber-safety-protection-against-corruption-ratified-and-published-mwp0rfcb)
