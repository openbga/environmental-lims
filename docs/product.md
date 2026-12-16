# OpenBGA Environmental LIMS: product scope

OpenBGA Environmental LIMS is a free, open-source laboratory information management system (LIMS) for environmental testing labs. This document says what the product must do, why, and in what order. It does not prescribe architecture. Domain claims cite public sources, linked under Evidence and limits so they stay checkable after cloning. Researched 2026-11-08.

## Working assumptions

Confirmed: lab type (commercial water, wastewater and soil lab) and one lab organization per deployment. Everything else, including first-release program and discipline focus, is a working default that can widen later (see Project decisions).

| Assumption | Consequence |
|---|---|
| Commercial water, wastewater and soil lab | First release works chemistry first (metals, nutrients, solids, BOD; organics later). Drinking water compliance, microbiology and other disciplines are deferred, not excluded, and the model should not block them |
| One lab organization per deployment | No tenant isolation layer. Clients are records inside the lab, not separate tenants |
| Staff roles plus client access | Roles: admin, sample custodian, analyst, reviewer, project manager. Authorization is a permission a lab grants to qualified staff, which may be the same people as reviewers. Clients see only their own work |
| Samples come from clients under a chain of custody (COC) | Receipt is a formal, recorded event, not a status flip |
| Results may feed permit reporting | Records must stand up to a permit or accreditation audit, but see "What this product claims" |

## What this product claims

OpenBGA Environmental LIMS supports a lab's own quality system. It does not make a lab compliant, accredited or certified. Accreditation (for example under the National Environmental Laboratory Accreditation Program, run by The NELAC Institute, TNI) and drinking water certification belong to the lab and its accreditation body. Do not write UI copy, README text or reports that claim compliance. Say "supports" and name the record or control.

Restricted standards (TNI, ISO/IEC 17025) are not reproduced here or in code. Requirements below come from public federal rules and EPA material, plus paraphrased public interpretations.

## The first journey

One complete path must work end to end before any breadth is added. A thin slice of every module is not the goal.

```
client + project -> order from COC -> receipt and inspection -> samples/containers
-> tests scheduled -> analytical batch with QC -> results -> QC and holding-time evaluation
-> analyst submit -> technical review -> approval -> versioned final report -> client view
                                                        (amendment creates a new version)
```

Acceptance outcomes for the first usable release:

1. A project manager creates a client, contact and project with a permit or program label, required turnaround, and report preferences.
2. A custodian enters a COC as an order: sample IDs, collection date and time, matrix, requested tests, collector name.
3. At receipt the custodian records cooler temperature, seal condition, container condition, field preservation checks and any discrepancy. Each discrepancy needs a disposition (proceed, qualify, hold, reject) and a note. Lab sample IDs are assigned.
4. Each sample shows its holding-time clocks and flags samples at risk or expired. Expiry is computed from the rules, never typed.
5. An analyst builds a batch for one method, adds samples and required QC samples, and enters or imports results.
6. Results carry value, unit, qualifier, reporting limit used, dilution, analysis date and time, analyst and method version. Non-detects are stored as non-detects, not as zero.
7. QC samples are evaluated against configured limits. A batch with failing QC cannot be approved without a recorded corrective action or disposition.
8. A qualified person other than the analyst performs technical review. Nobody reviews their own results. Reviewers can return results with a reason, which creates a visible re-analysis or correction trail.
9. Release is an explicit, recorded authorization by a user holding that permission: who, when and what was authorized. The reviewer may hold it. No extra approval step is required by default.
10. The system produces a final report as a stored, immutable PDF with a unique ID and version.
11. A change after issue produces a new report version that references the original, states the reason and shows what changed. The original stays retrievable.
12. A client user signs in and sees only their own projects, sample status and issued reports.
13. Every change to a result, status, limit or report is traceable: who, when, old value, new value, reason.

A demo seeded with synthetic data (invented clients, sites and values) must complete this journey. Use clearly fake names such as "Example Utilities" or "Test Creek Outfall 001".

## Domain rules that must be right

These are the rules where a plausible but wrong implementation misleads a lab. Details beyond these are for implementers to research per method.

| Topic | Rule | Source |
|---|---|---|
| Holding time start | Grab sample: clock starts at collection. Composite: at end of collection. So collection date and time (with time zone) are required fields | 40 CFR 136.3 Table II fn. 4 |
| Holding time end | Limit is time to the start of analysis, not to completion. Some limits are short: pH and total residual chlorine within 15 minutes, E. coli incubation start within 8 hours (Clean Water Act methods) | 136.3 Table II, fn. 22 |
| Model shape | Express a holding rule as start event, end event and duration, so separate preparation and analysis limits (common in organics) also fit. This is general practice, confirm per method | Not verified |
| Exceeding a hold | For Clean Water Act compliance monitoring, results past the limit are not valid unless stability data and a regional variance exist. Other programs differ. The product flags and qualifies. It never silently passes or deletes | 136.3 fn. 4, 136.3(e) |
| Preservation | Preservation is a per-method rule, not a lab-wide policy. Where a method's rule requires cooling to 6 C or below without freezing (many Clean Water Act aqueous methods), that rule forbids rounding a reading down to pass. Always keep the original reading, with unit and instrument or thermometer if known, and evaluate it against the rule of each requested method. Some tests have no temperature requirement, and other methods use different limits | 136.3 fn. 18 |
| Examples | Nitrate and BOD: cool, 48 hours. Most metals: nitric acid to pH below 2, 6 months. Mercury (cold vapor atomic absorption): 28 days. Illustrative only, boron, hexavalent chromium and other analytes differ | 136.3 Table II |
| Method-specific | Containers, preservation and holding times differ by method and matrix. Seed a small editable set, never hard-code in logic. The starter files under Setup are that set: a laboratory downloads them, checks and edits each row, and imports them. Table II sets its limits per parameter, so a holding rule covers every analyte of its method and matrix or names one analyte, whose rule then replaces the method-wide rule for that analyte and clock. A starter method that covers parameters with different limits carries a method-wide rule at the shortest limit and a rule for each analyte with a longer one | Table II, SW-846 |
| QC elements | Methods call for demonstration of capability, method detection limit (MDL), blanks, laboratory control samples, matrix spike and duplicate, calibration checks, surrogates, control charts and corrective action. Frequency and limits come from the method or lab SOP | 40 CFR 136.7 |
| Batches | Preparation batch and analytical batch can differ. QC frequency is defined per method, so do not hard-code "one per 20" | 136.7 |
| MDL | Determined from spiked samples and method blanks, using the greater value. Spikes run each quarter the method is used, and the MDL is recalculated at least every 13 months | 40 CFR 136 App. B Rev. 2 |
| Reporting limits | Vary per result: dilution, sample size and soil moisture all change them. Store the limit applied to each result, not only the method default | General practice |
| Calculated results | Where a result is worked out from bench readings, the readings are the original observations: keep each one exactly as read, with its unit. Carry the arithmetic at full precision and round once, at the end. How a value is rounded is the laboratory's documented choice: significant figures or decimal places, and whether a dropped 5 goes to the even digit or always up. A method can ask for different rounding by the size of the result. Keep the calculation and its version with the result so the reported value can be worked out again. A typed or imported value is never rounded | NIST SP 811 B.7.1; NIST GLP 9 (2019); USGS I-3765-85, section 8 |
| Preparation factors | The solution an instrument reads is not the sample: a measured portion was digested, extracted or diluted to a final volume first. Take the reading back to the sample with the amounts actually prepared (final volume over the volume or weight prepared) and any further dilution, and take the reporting limit with it by the same factors. The amounts are readings: keep them with the result | EPA 200.7 Rev. 4.4, sections 12.3 and 12.5; SW-846 6010D Rev. 5, section 12.1. For the reporting limit: general practice (the EPA CLP SOM01.2 equations, 2007, adjust a contract quantitation limit the same way) |
| Dry weight and percent solids | A soil result is on the basis of the portion as weighed. Where the portion is weighed as received and a dry-weight result is wanted, divide by percent solids ÷ 100. Where the method dries the portion before weighing, the result is already dry weight and nothing is divided, so the correction is never inferred from the basis alone. Percent solids (dry ÷ wet × 100) and percent moisture ((wet − dry) ÷ wet × 100) are shares of the sample as received. A dry-weight result says which percent solids it was worked with, and where that came from | SW-846 6010D Rev. 5, sections 11.5 and 12.2; EPA 200.7 Rev. 4.4, sections 11.3, 12.5 and 12.6; EPA CLP SOM01.2 equations (2007), Exhibit D, Low/Medium Volatiles, EQ. 6 and 8a |
| Titration worksheets | Retain initial and endpoint burette readings, sample aliquot volume and actual standardized titrant normality. Alkalinity to pH 4.5 and EDTA hardness use titrant volume × normality × 50,000 ÷ sample mL, in mg/L as CaCO3. Low alkalinity uses (2B − C) instead of titrant volume, with B and C the cumulative volumes to the two endpoints. Keep both endpoint pH readings: the first is 4.3–4.7 and the second is 0.3 lower. These are explicit calculations selected for a test; neither titrant strength nor the choice of procedure is inferred | EPA 310.1 sections 6–7 and EPA 130.2 section 8, historical public method texts read 2026-11-15; the application boundary is a product choice, not a current regulatory-approval claim |
| BOD bottle worksheets | Retain each bottle’s identity, initial and final dissolved oxygen, sample aliquot and filled bottle volumes, entered seed correction in mg/L, its source, and the analyst’s inclusion or exclusion with a reason. Calculate each concentration as (initial DO − final DO − seed correction) × bottle volume ÷ sample volume, then take the mean of the selected bottles and apply the common preliminary dilution. Round only the final mean. The laboratory chooses usable bottles and supplies its reporting limit; the worksheet does not establish that a method or QC requirement was met | Washington Ecology publication 91e20, BOD item 24 (historical equation); Wisconsin DNR BOD Seed and Method Details (public guidance), read 2026-11-15. Equal bottle weighting and the 12-bottle bound are product choices |
| Records | Monitoring records must show sample date, place and time, who sampled, analysis dates, who analyzed, method and result. Keep at least 3 years for NPDES. Make retention a lab setting because states and accreditors may require longer | 40 CFR 122.41(j) |
| Certified scope | Drinking water compliance samples count only if a lab certified by EPA or the state analyzed them. Some field measurements are exempt. A register of which methods, analytes and matrices fall in the lab's certified or accredited scope per program, with marking of results outside it, is milestone 4 work with the deferred drinking water and program support. Until then the product holds no scope register, performs no scope check and makes no certification or accreditation claim | 40 CFR 141.28; EPA 815-R-05-004 |
| Laboratory identity on reports | A report names the laboratory and gives its address. A certificate or laboratory ID is not required on every report. Where one is printed it reads as a claim of that certification: it should be the certificate valid when the report is issued, and results outside its scope must be identified. The product prints the address, contact details, logo and certificates the laboratory recorded, leaves a certificate off a report issued outside its recorded validity and tells the preparer, and prints a statement that results were not checked against any scope unless the laboratory supplies its own. The laboratory's own logo is presentation only. Accreditation body symbols are the laboratory's to use under that body's rules | NY ELAP quality systems checklist items 5133 (2023-11-22) and Certification Manual Item 132 (2024-02-12); TCEQ accreditation page (2026-09-18); 25 Pa. Code 252.401(j) and 252.705, read as a 2015 draft and a summary. Other states not reviewed |
| Amended reports | A change after issue must be clearly identified with reason. An amendment is a further document that names the original, and a replacement names what it replaces | ISO/IEC 17025:2017 7.8.8, via European Accreditation interpretation |
| Electronic records | Electronic records are acceptable if secured with an audit trail and access control | TNI interpretation, via secondary summary |
| Chain of custody | Sign at each transfer, seal containers, record seal condition and discrepancies at receipt, compare labels, COC and sample appearance, check field preservation. Practice from EPA program guidance, details vary by program and client | EPA guidance (CLP, Region 4, MARLAP) |

### Intake master data

What the intake records carry, and why. Reviewed 2026-11-10 against public sources; US practice, no single mandated form.

| Record | Carries | Basis |
|---|---|---|
| Client | Account code, primary contact, mailing address, separate invoice-to contact and address, payment terms, purchase-order-required flag, report instructions | Commercial chain-of-custody forms keep report-to and invoice-to as separate blocks ([Pace COC instructions](https://www.pacelabs.com/chain-of-custody-forms/instructions-general/)). Payment terms and the PO flag are general practice, not verified |
| Project | Number, regulatory program, permit or program ID, site and state of sample origin, standing PO, laboratory project manager, standing instructions | Same forms ask for project, site or facility, state of origin and regulatory program |
| Chain of custody | PO, standard or rush turnaround, delivery method, carrier and tracking, cooler count, special instructions | Carrier and airbill belong on the custody record ([CLP Sampler's Guide 2020](https://www.epa.gov/sites/default/files/2021-03/documents/samplers_guide_clp_guidance_for_field_samplers_november_2020.pdf)) |
| Sample | Field designation (field sample, duplicate, field, trip or equipment blank), source within the matrix (for example groundwater, effluent, sediment), remarks, coolant on arrival | Field QC types and matrix detail follow public EDD valid-value lists ([EPA Region 2 EDD valid values, 2019](https://19january2021snapshot.epa.gov/sites/static/files/2019-05/documents/r2validvaluesreferencemanual_region2_may_2019.pdf)); ice on arrival is part of the 40 CFR 136.3 Table II cooling footnotes |
| Container | Type, preservative and condition chosen from starter lists | Container and preservative vocabulary of 40 CFR 136.3 Table II and common COC forms |

Rules that follow:

- The analytical matrix stays water, wastewater or soil because tests, limits and holding rules are defined per matrix. The sample source is a descriptor inside it and must belong to it.
- Field QC designation describes what the client sent. Laboratory QC samples stay in analytical batches.
- Pick-lists for observations and containers are starter vocabularies with an "Other" entry, stored as text. They are not method requirements, and values recorded before a list existed stay valid. Receipt records the container and preservative observed for the sample independently of the lab’s bottle supply catalog.
- Informational fields (payment terms, PO required, report instructions, delivery method) trigger no automatic invoicing, emailing or blocking.
- New reports print the client mailing address and, when recorded, the sample source, field designation and coolant. Issued reports never change. New reports also print the laboratory's address, contact details, logo and marked certificates from the laboratory profile (see Laboratory identity on reports above).
- Not recorded as structured data yet: field measurements, soil depth, field-filtered flag, QC deliverable level, quote link on the chain of custody.

### Why this shapes the design

- **Time precision matters.** Several limits are measured in minutes or hours. Dates alone are not enough.
- **Reported data is a snapshot.** Limits, units, method version and qualifiers change over time. A report must always be reproducible exactly as issued.
- **Independent review is a control.** Nobody reviews their own results, and authorization is explicit and audited. Beyond that, who may review or authorize follows the lab's own roles.
- **Never overwrite.** Corrections add a record with a reason. History is the product's main trust feature.

## Milestones

| Milestone | Scope | Exit condition |
|---|---|---|
| 1. Core journey | The 13 acceptance outcomes above: configuration of methods, analytes, units, rules and limits; one worked chemistry method set for water and soil; manual and file result entry; PDF report; read-only client view; audit | Synthetic demo completes receipt to amended report with no manual database edits |
| 2. Throughput and delivery | Quotes and price lists, client-submitted COC and pre-login, bottle and label printing, two configured instrument-file layouts (long CSV and wide TSV, each mapped explicitly with preview and provenance), control charts, MDL study records (dated observations, calculation and independent adoption, not quarterly-use coverage tracking), one exploratory electronic data deliverable (EDD) export, scheduling by due date, subcontracted tests | Real lab can run a week of routine work |
| 3. Quality system and operations | Standards, reagents and inventory with expiry, instrument calibration and maintenance, analyst training and demonstrations of capability, nonconformance and corrective action, sample storage and disposal, retention policies, laboratory announcements for staff, client users and the sign-in page | Lab can show equipment and personnel records beside sample data |
| 4. Programs and breadth | Program certification or accreditation scope register and marking (drinking water first), more deliverable formats (federal and state), permit-reporting exports, additional disciplines such as microbiology, multi-lab | Chosen later by the project |

Milestones 1 to 3 are implemented, with the limits in [Workflow rules and limits](workflows.md). What comes after them is the public [roadmap](../website/about/roadmap/index.html), published at <https://openbga.github.io/environmental-lims/roadmap/>. It carries no dates and sorts the remaining work into Next, Later and Exploring. Of calculated results at the bench, seed-control calculations, automatic bottle eligibility, CBOD-specific records and other titrations are not built. The roadmap is the one list of planned work: change it in the same increment when an area ships or the order changes, and keep this document for the requirements and domain rules of work being built. Its order rests on the public rules cited here and on its own page, on public laboratory system requirements and on the gaps recorded in these documents, reviewed 2026-11-15.

For the first stable release, CI rehearses the upgrade of a populated synthetic installation from
`main` on a restored PostgreSQL backup, and a deployer can check a restored database's stored
files, record counts and history protections against inventories saved with the backup.
[CONTRIBUTING](../CONTRIBUTING.md#continuous-integration) lists what the rehearsal checks;
[Operations](operations.md) holds the backup, restore and verification commands and how to read
the published upgrade notes. Publishing the first tagged release and its maintainer-reviewed
notes remains on the roadmap.

Instrument-file support uses explicit long/wide CSV/TSV mappings and, from 2026-11-15,
plain XLSX worksheets. An analyst names the visible worksheet for each upload and previews
its values against the batch before confirming. Text and stored numeric decimal text are
preserved without binary-float conversion; display formatting does not supply significant
digits, units or leading zeros. Digits already lost when a spreadsheet was saved cannot be
recovered. Identifiers and analysis timestamps must be text. Formulas, cached formula results,
merged cells, error cells and typed dates in the selected sheet are refused; hidden rows and
columns are included. Macro-enabled, encrypted and external-link workbooks are outside this
bounded input format. From 2026-11-24, confirming a standard CSV or mapped CSV, TSV or XLSX
result upload retains a staff-downloadable copy on the analytical batch. The stored bytes,
import audit event and result revisions commit together. A workbook copy includes all its
sheets, even when the analyst imports just one. The import keeps the file digest, selected
worksheet, row and column provenance and mapping snapshot as applicable. Earlier imports
keep the provenance recorded at the time. Confirmation rechecks the source and current records. Resource bounds (1 MiB upload,
20 MiB expanded workbook, 200 ZIP members, 10,000 worksheet rows, 256 columns, 100,000 cells and
2,000 results/blank mapped cells) are product choices for synchronous processing. Setup imports
remain CSV-only. Qualifying a particular instrument/software export still requires representative
files; these mappings are not vendor-qualified adapters.

Analysts can export a generic CSV run list of the current analytical batch's assigned tests and
recorded QC samples for instrument setup. It includes sample disposition and disposal state,
current configured units and limits, and the latest result's explicitly recorded preparation
identity only when that revision belongs to this batch. It never chooses an aliquot, supplies
missing QC or calibration standards, assigns injection order, or sends commands to an instrument.
Analysts can also download a two-row CSV template, give the columns their instrument’s headings,
and move or remove columns. They keep the template locally and can reuse it on another batch.
The same CSV template can produce a comma-separated CSV or a tab-separated TSV. Both
use UTF-8 and double quotes to enclose fields containing a delimiter or quote. An embedded
quote is doubled. Both formats use the same current batch values and row order as the
standard download. The laboratory checks the layout and verifies the intended run.
Staff can export the current inventory even after a batch closes. Synchronous downloads have a product limit
of 2,000 rows; formula-like text is refused without rewriting identifiers. No vendor
qualification or analytical acceptance is implied. Vendor-specific run formats remain roadmap work.

Run calibration evidence, added 2026-11-15, records the instrument-reported fit/equation,
standard references and exact concentration/response text for one test in an analytical batch.
Each record freezes its method, analyte, units and recorded equipment identity. An analyst may
explicitly choose that curve and one calibration-verification QC observation on a new result
revision through the single-result form; no curve is inferred for grid, file or BOD-bottle entries.
Corrections add distinct records and result revisions. Selected evidence is retained in the result
and new report snapshots; issued versions remain unchanged. A superseded selected verification
requires a new result revision, and people who recorded the selected curve or check cannot review
or release that result. Existing configured QC checks still apply.

Staff can compare the recorded standards with a linear or quadratic fit on the calibration
detail page. Both fit response against concentration with a free intercept. Staff choose equal
weights, inverse concentration (1/x) or inverse concentration squared (1/x²) according to their
method and SOP. Each recorded point contributes separately, including replicates. To solve the
equations, a line needs two distinct concentrations and a quadratic needs three. Both inverse
options require positive concentrations throughout. Existing links that specify only the
weighting open the linear fit.

The worksheet shows the coefficients, the predicted response and the signed residual
(observed minus predicted) for each standard. For a quadratic it also reports the direction of
response across the recorded concentration range, including a turn inside the range or a
horizontal tangent at an endpoint. The worksheet calculates from exact values and rounds only
for display, to at most 12 significant digits. The instrument-reported model remains the
evidence linked to result revisions.

For linear and quadratic fits with a fitted intercept, staff can see the coefficient of
determination (R²). It measures the fraction of variation in the observed responses explained
by the fit. The worksheet calculates 1 − (weighted residual sum of squares / weighted total
sum of squares). The total is measured around the weighted mean response, with each
recorded replicate included. When all observed responses are equal,
the total is zero and R² is undefined.
[Weighted, centered total sum of squares and R²](https://www.statsmodels.org/stable/_modules/statsmodels/regression/linear_model.html#RegressionResults).

For an unweighted linear fit with a fitted intercept, the worksheet also reports the signed
Pearson correlation coefficient (r) between recorded concentration and observed response.
Each recorded standard, including a replicate, contributes once. A negative value indicates
that response tends to decrease as concentration increases. A value of zero indicates no
linear association. Constant responses leave the correlation undefined. Staff interpret r under
their method and SOP. US EPA Method 8000D discusses this use of r for unweighted linear
regression with both coefficients fitted. [US EPA SW-846 Method 8000D Rev. 5, March 2018,
§11.5.2.2, checked 2026-11-21](https://www.epa.gov/sites/default/files/2015-12/documents/8000d.pdf#page=37).

US EPA Method 8000D discusses R² for linear and nonlinear calibrations. Staff interpret it
alongside the residuals and their method’s acceptance criteria.
[US EPA SW-846 Method 8000D Rev. 5, March 2018, §§11.5.2.2 and 11.5.3.1, checked 2026-11-20](https://www.epa.gov/sites/default/files/2015-12/documents/8000d.pdf#page=37).

For US methods, EPA SW-846 6010D Rev. 5 (July 2018), section 10.7, recommends inverse weighting
for multipoint ICP-OES calibration. EPA SW-846 8000D Rev. 5 (March 2018), section 11.5.2,
discusses weighting for linear regression in chromatography and excludes zero-concentration
points for that procedure. Section 11.5.3 recommends at least six levels for a quadratic and
advises checking that the slope keeps the same sign throughout the calibration range and is
nowhere zero. Staff apply their method's requirements for levels, model selection and acceptance.
The worksheet is for inspection. [US EPA Method 8000D](https://nepis.epa.gov/Exe/ZyPURL.cgi?Dockey=P1016J8Z.txt)
and [US EPA Method 6010D](https://nepis.epa.gov/Exe/ZyPURL.cgi?Dockey=P1017DDQ.txt), checked 2026-11-19.

The **Linear through origin** option fixes the intercept at zero before fitting the slope.
Staff can choose equal weights, 1/x or 1/x². Leaving the weighting blank uses equal weights.
For concentration x, response y and weight w, the fitted slope is Σ(wxy) / Σ(wx²).
Each recorded standard and replicate contributes once. Staff can inspect the predicted
response, residual and back-calculated concentration at each measured level. The worksheet
requires at least two distinct positive concentrations and adds no point at the origin.

The laboratory selects the model and weighting allowed by its method. The US EPA’s February 2018
protocol for new wastewater methods describes weighted regression through the origin in
Appendix G, section 2.1.1. SW-846 Method 8000D Rev. 5 (March 2018), section
11.5.2.1, advises against weighting a regression forced through the origin. The worksheet
shows that guidance when staff combine the two. Under Method 8000D the lowest analyzed
standard still sets the lower end of the demonstrated range. Sources checked 2026-11-22.
[US EPA new methods protocol](https://www.epa.gov/sites/default/files/2018-03/documents/chemical-new-method-protocol_feb-2018.pdf)
and [US EPA Method 8000D](https://www.epa.gov/sites/default/files/2015-12/documents/8000d.pdf).

For external standards, staff can also compare the instrument response per unit of recorded
concentration at each point. Each standard, including a replicate, contributes equally to the
mean calibration factor. The predicted response is the mean factor times the standard
concentration. The worksheet shows the sample standard deviation of the factors in the same
units and, for a positive mean, the relative standard deviation as a percentage. A zero or
negative mean leaves that percentage unavailable. The worksheet requires two distinct positive
concentrations to compare levels. The laboratory determines how many levels its method requires.

US EPA SW-846 Method 8000D Rev. 5 (March 2018), sections 11.4.2 and 11.5.1, allows concentration
as the denominator for an external-standard factor and describes how to evaluate the variation
among factors. Section 11.5.1 recommends at least five calibration levels for this model. The
worksheet uses the recorded concentration units throughout. Staff apply the acceptance criteria
in their method and SOP.
[US EPA Method 8000D, checked 2026-11-20](https://www.epa.gov/sites/default/files/2015-12/documents/8000d.pdf).

Staff can use the observed response of each calibration standard to back-calculate its
concentration for either linear fit or the average external-standard factor. The worksheet
uses the unrounded slope and intercept, or the unrounded mean factor. A zero slope or factor
makes the inverse unavailable. A zero recorded concentration can still have a back-calculated
concentration, but its percent error is undefined. Negative and out-of-range estimates remain
visible so staff can inspect the fit at the ends of the range.

For a quadratic fit, the worksheet gives a back-calculated concentration only within the
range of recorded standards. The fitted curve must increase or decrease across that range,
and the observed response must lie between the two fitted endpoint responses, inclusive.
This gives staff one possible concentration. A curve with a horizontal tangent at an endpoint
can still give a unique answer. A curve that turns inside the range or has constant response
makes back-calculation unavailable for every row. A quadratic that reduces to a straight line
uses the same range restriction. Percent error uses the unrounded concentration.

The closed-range check is a product choice for inspecting recorded standards. A laboratory
using US EPA Method 8000D should also consider the guidance in section 11.5.3.2 to check
for zero slope anywhere in the calibration range.
[US EPA Method 8000D Rev. 5, March 2018, checked 2026-11-20](https://www.epa.gov/sites/default/files/2015-12/documents/8000d.pdf#page=39).

US EPA SW-846 Method 8000D Rev. 5 (March 2018), section 11.5.4.1, describes comparing
recalculated and known calibration levels. The worksheet displays the magnitude of their
difference as a percentage of the recorded concentration. Staff may enter the maximum absolute
percent error from their procedure and, if applicable, a separate maximum for the lowest
recorded concentration. That second maximum applies to every replicate at that concentration.
The worksheet compares each unrounded error with its applicable maximum. Equality is within
the maximum. A zero concentration or unavailable back-calculation leaves the comparison
unavailable for that standard. The limits apply to the current worksheet view. The laboratory
makes the acceptance decision under its own method and SOP.
[US EPA Method 8000D Rev. 5, March 2018, §11.5.4.1, checked 2026-11-21](https://www.epa.gov/sites/default/files/2015-12/documents/8000d.pdf#page=39).

Staff can inspect relative standard error (RSE) across the recorded calibration points for
all four worksheet models. US EPA SW-846
Method 8000D Rev. 5 (March 2018), section 11.5.4.2, defines it as a percentage. The worksheet sums
the squared relative concentration errors, divides by the number of points minus the number
of fitted terms, takes the square root and multiplies by 100. The average factor and the line
through the origin each fit one parameter. A line with a fitted intercept uses two and the
quadratic uses three, even when its quadratic coefficient is zero. Each
replicate counts as a point. The selected weights affect the fitted coefficients. Each point
contributes once to the error calculation using the unrounded fit. RSE requires nonzero
recorded concentrations and positive degrees of freedom. For a line, its slope must be
nonzero, and for an average-factor fit, its mean factor must be nonzero. The US EPA identifies
one fitted parameter for a line through the origin in its 1998 clarification of the RSE formula.
[US EPA SW-846 clarification, August 7, 1998, attachment 2, p. 9, checked 2026-11-24](https://www.epa.gov/sites/default/files/2015-10/documents/memo7.pdf#page=16).

A quadratic needs at least four recorded points across at least three distinct concentrations
for this statistic. Every standard must have a nonzero recorded concentration and a unique
back-calculated concentration in the recorded range. If any standard lacks either, staff can
still inspect individual rows and see why the overall statistic is unavailable. Staff apply
their method's acceptance criteria. [US EPA Method 8000D Rev. 5, March 2018, §11.5.4.2, checked 2026-11-22](https://www.epa.gov/sites/default/files/2015-12/documents/8000d.pdf#page=40).

For an analytical batch, an analyst can transcribe the instrument's actual injection sequence
and name the source record. Each run has its own reference within the batch. A position has
the instrument label and the analyst's classification as a sample, verification, standard,
blank or other injection. Repeated labels occupy separate positions. A transcription holds
1–200 consecutive positions starting at one, a product limit for review in one worksheet.
Closing a batch freezes its membership. Analysts can still record sequence evidence or correct
a transcription with a reason. Each version retains its entries, author, source and timestamp.

Staff can find the nearest earlier and later injections marked as verifications for each
sample in that version. Staff can also count sample injections between consecutive verifications
and in any positions before the first or after the last verification. Repeated sample
injections count individually. Consecutive verifications have zero samples between them.
A run without a verification shows one interval with both ends missing. Staff can enter a
maximum sample count for comparison. The worksheet shows missing ends independently of
the count and saves no decision. The laboratory checks the original run, the applicable
analyte, the verification results and the method's requirements. Instrument
labels alone do not establish a link to a sample, a QC observation or a result revision.
For example, US EPA SW-846 Method 6010D, Rev. 5 (July 2018), section 10.8.5, specifies checks
during the run and at its end. The laboratory supplies the applicable frequency and
acceptance criteria.
[US EPA Method 6010D, checked 2026-11-20](https://nepis.epa.gov/Exe/ZyPURL.cgi?Dockey=P1017DDQ.txt).

For each result revision that cites a calibration verification, staff can inspect the recovery
assessment recorded when the QC observation was entered. The result shows the recorded outcome,
recovery percentage and limits when available, along with whether a later correction superseded
that observation. On a calibration record, staff can find every revision that cites a
superseded verification or one that failed its recovery assessment at entry. A single failed
observation can affect several samples. A later passing correction leaves earlier revisions
linked to the original failure. Each sample link opens the specific revision that cited the
evidence. The comparison uses the recorded outcome even after limits change. The table
distinguishes a missing assessment from an observation recorded as not evaluated. The batch QC
and approval records remain the sources for subsequent evaluations and dispositions.

Method-specific verification bracketing remains with the laboratory. EPA 200.7 Rev. 4.4
(1994), sections 9.3.4 and 11.4.4, and SW-846 6010D, sections 10.7–10.8, describe different
verification arrangements. Each calibration record can hold up to 50 standard points, and
each result revision can link to one verification. These are product bounds. The calibration
record accepts negative instrument responses and retains the supplied standard references. [US EPA Method 200.7 Rev. 4.4, checked 2026-11-15](https://nepis.epa.gov/Exe/ZyPURL.cgi?Dockey=P10177CN.txt).

Analysts share a dashboard queue for results returned from technical review. The time waiting
starts when the reviewer returns the current revision. Analysts can open the oldest return
first, read the reviewer's reason and go directly to the result. Saving a correction clears
that reminder and keeps the earlier decision in the result history.

Account-hold notices, added 2026-11-16, are the first invoicing increment. Project managers
and administrators can mark a client on hold and record a staff note. Client edits retain the
actor, reason and old/new values and reject stale changes. Staff see the current notice while
receiving samples and on the report-release preview. It is informational: the laboratory decides
what to do, and neither receipt nor release is automatically blocked. The flag is distinct from
client inactivity, sample disposition, QC holds and explicit release authority. Notes remain
internal and are excluded from client pages, report snapshots, PDFs and deliverables. Clearing
the flag retains the note for staff unless explicitly changed. The 500-character note bound and
notice-only behavior are product choices, not billing or regulatory requirements. There is no
balance calculation, invoice, automatic payment action or accounting integration in this increment.

Draft invoices, added 2026-11-16, let project managers and administrators prepare charges from
the current requested tests on a received order and an explicitly selected active price list
or accepted quote version. Every test needs a recorded price. Amounts use exact USD decimals,
and each draft retains the source test identities, sample dispositions, selected pricing source
and billing details used to
prepare it. The order PO takes precedence over the project's standing PO; a blank invoice
address uses the client's mailing address. Blank invoice contact/email use the primary contact/email.
Later source changes do not update a draft.
Staff review the included work and may edit the billing details, descriptions, quantities and
prices with a reason. Inclusion does not establish that a test is chargeable, completed or
analytically accepted. One active draft per order and a 200-line limit are product bounds.
Creation, edits and cancellation retain attributed history and reject stale submissions;
cancelled drafts remain available internally. Project managers and administrators handle
issuance and manual delivery. Payments stay in the accounting system. Staff can export the charges after issuance.

Accepted-quote pricing, added 2026-11-16, is an explicit alternative to a price list. The quote
must be accepted for this client and either this project or no particular project, and the
selected issued version must be the accepted version. Its full set of test identities and
quantities must exactly match the received order, with one quote line per test definition.
Missing, extra and duplicate test lines are refused; nothing falls back to a list or
is silently omitted. Each received requested test copies its quoted description and exact unit
price at quantity one. The draft retains the accepted version, its number/title/acceptance
snapshot and each source quote line through later edits and cancellation. Billing details and
PO still come from client/project/order records; quote terms are not copied. The quote's
valid-until date governs acceptance, not use of an already accepted version.

Quote fees and discounts, added 2026-11-16, transfer once per accepted quote line after the
received-test lines. Their kind, description, positive whole-number quantity, signed USD unit
price and source quote line are retained; they have no sample or requested-test identity.
Tests and fees use nonnegative prices; discounts use zero or negative prices, in whole cents.
The combined draft is limited to 200 lines and a nonnegative total. These sign and size rules
are product bounds, not tax or accounting requirements. Reasoned edits can change descriptions,
quantities and prices but preserve every line, its kind and provenance. Discounts are fixed
amounts multiplied by quantity; percentage discounts are not supported.
Matching and transfer are per order and do not allocate a quote across multiple orders.

Manually added fees and discounts, added 2026-11-16, extend an active draft without changing
its original received-test or quote snapshot. A project manager or administrator chooses the
kind, description, positive whole-number quantity and signed whole-cent USD price and gives a
reason. Each added line has a distinct manual origin, without a fabricated sample, test or quote
link. The same sign rules, combined 200-line bound and nonnegative total apply. Adding a line
rechecks the locked draft revision and records its actor, reason and before/after state together.
Every line stays in the draft with its kind and origin fixed; staff correct an unwanted amount
to zero with a reason or cancel the draft. Cancelled drafts cannot receive more lines. These are
product choices for retained internal billing preparation, not tax or accounting requirements.

Draft due dates, added 2026-11-17, are optional calendar dates entered by project managers or
administrators while editing a draft. Existing and new drafts start without one. Setting,
changing or clearing a date requires a reason and preserves the before/after values with the
actor and revision; stale and cancelled drafts refuse changes. An entered date takes precedence at issuance. Staff
can enter a past date to record an earlier agreement. The directory supports inclusive date-range
filters and date sorting. A date is preparation for billing, not evidence of an issued invoice,
an outstanding balance, payment or delinquency.

At issuance, a draft with no entered due date and Net 15, 30, 45 or 60 days in its saved billing
details offers the issuer a proposed date. It counts calendar days from the invoice date in the
deployment time zone, including weekends and holidays. The issuer can accept the displayed
date or leave the invoice undated. If the issue date changes before confirmation, the issuer
must review the new proposal before accepting it. An accepted date is retained on the billing
record, in the issuance history and on the original invoice PDF. Due on receipt, prepaid and
unspecified terms have no fixed interval from issue and offer no proposal.

Net terms measured from the invoice date in calendar days follow established invoicing
practice. Offering the date for staff confirmation is a product choice. [Customer payment
terms, Microsoft Learn, checked 2026-11-17](https://learn.microsoft.com/en-us/dynamics365/finance/general-ledger/tasks/establish-customer-payment-terms).

Manually recorded tax lines, added 2026-11-17, retain an externally determined tax amount
on an internal draft. Staff choose Tax, enter the nonnegative whole-cent USD amount at quantity
one, describe its basis or assessment source, and give a reason. Separate assessments may use
separate lines. Each tax line has a manual origin and no sample, test or quote reference. It
participates in the exact draft total, stays present through corrections and cancellation, and
uses the same authorization, revision and audit gates as other manual lines. An unwanted amount
is corrected to zero with a reason; a missing tax line makes no tax determination.
The application does not determine taxability, jurisdiction, rates, exemptions or a taxable
base, and changing other charges never recalculates a recorded tax amount. Staff review the
assessment whenever charges change. These are recordkeeping product choices, not tax advice or
a qualification of the amount entered. Automatic tax calculation remains separate work.

These are deliberately bounded product choices for whole-order draft preparation, not a
contract interpretation or billing qualification. Quote quantities are matched per order;
no cumulative consumption, reservation, repeated-use prohibition or ledger is implied. Staff
review applicability before creating a draft and retain responsibility for reasoned later edits.
Accepted quotes becoming invoice sources are an established software pattern
([Stripe quote acceptance](https://docs.stripe.com/api/quotes/accept), checked 2026-11-16).

Invoice issuance, added 2026-11-17, lets a project manager or administrator finalize a
reviewed draft for manual delivery. The invoice has its own number. It freezes the issuing
laboratory, billing details, due date if present, itemized USD charges and total.
The document labels tax amounts as Tax and keeps their assessment references internal.
Every download returns the PDF stored at issue, including after later source edits or a
void. An order can have one active draft or issued invoice. A reasoned void retains the
issuer, original document and history, and permits a new draft from the order's current
sources. Staff keep responsibility for sending invoices, handling corrections with clients
and recording payments in their ledger. The application emails no invoice and exposes no
invoice through the portal.

Finalization and voiding follow an established invoice workflow. The roles, identifiers,
document contents and replacement procedure above are product choices. [Invoice lifecycle,
checked 2026-11-17](https://docs.stripe.com/invoicing/overview).

An issued invoice can supply a CSV for manual accounting import (added 2026-11-18).
Project managers and administrators can download one row per issued line. Each row identifies
the invoice and line position, client and client account code, purchase order, source order
and payment due date when supplied. Discounts keep their signed USD price and amount. Tax
lines carry the issued display description. The invoice number and line position let staff
identify repeat downloads. Only an invoice still in Issued status can be exported. Staff map
the file to their accounting system, check its treatment of discounts and tax, and reconcile
any subsequent void there.

One row per charge with a repeated invoice number supports manual column mapping. The receiving
system determines the required fields and which charges it accepts. [US invoice import guidance,
checked 2026-11-18](https://quickbooks.intuit.com/learn-support/en-us/help-article/import-export-data-files/import-multiple-invoices/L7E9Xrd8l_US_en_US).

A client can read the current issued result table in the portal and download any issued version
of its own report as CSV or as an Excel workbook (.xlsx). In either standard download, each row
identifies the report version and sample and carries the reported result text, unit, qualifiers
and reporting limit from that issue. Historical downloads use the original issue after an amendment.
Clients can use the same two-row CSV template in either format to select fields and set column
headings and order. They keep the template locally. Both downloads preserve issued row order.
The Excel worksheet stores values as text so sample IDs retain leading zeros and results keep
the precision and qualifiers the laboratory reported. If a selected value cannot be written
exactly in the workbook, clients can download that version as CSV. The stored PDF is the report of record.

Each issued version also has a ZIP package containing its stored PDF and standard results CSV.
Receipt staff can request a separate QC summary on a chain of custody. The release preview
identifies the selected samples, and the issue freezes that choice. For a report spanning
multiple orders, the text summary covers the analytical and preparation batch tests linked to
the selected samples. It uses the same client-scoped evidence and withholding as the issued
report. An order edit can affect a later issue. Earlier versions keep their original selection,
and versions issued before this option have a PDF and CSV package.

Clients can open the result history for a sampling location from an issued report. Within the
client’s project, the history matches the location text exactly as issued and shows the latest
issue of each report, ordered by sample collection time. If two distinct reports include the
same result, both appearances retain their report number and version. The issued values, units,
qualifiers, reporting limits, matrix, result basis and method give the client the context for
reading the series. Earlier issues remain available in the report’s version history.

From a result in that history, a client can enter an upper limit in the issued unit. The
comparison covers the same analyte, matrix, unit and reporting basis at that project location.
It shows whether an unqualified numeric result is above, at or below the supplied value using
the exact issued decimal. Non-detects and qualified results retain their issued wording, with
a reason the comparison was withheld. This includes a qualification recorded at receipt,
for the result’s preservation, or against its test in the analytical or preparation batch.
Soil results need a recorded wet or dry weight basis. The limit and the outcome belong to
the comparison view. The issued report remains the source for the method and qualification.

This conservative comparison is a product choice. For example, the US EPA’s Superfund
inorganic data review guidance distinguishes estimated quantities from non-detects. The portal
leaves interpretation of those results to the client and laboratory.
[US EPA guidance, General Table 1, November 2020, checked 2026-11-19](https://www.epa.gov/sites/default/files/2021-03/documents/nfg_for_inorganic_superfund_methods_data_review_november_2020.pdf).

Since 2026-11-19, a client preparing a discharge monitoring report can pair one concentration
from its current issued report with the corresponding sampling-day flow in million US gallons
per day. The daily load worksheet shows the issued concentration and unit, its value in mg/L
and the product of that value, the entered flow and 8.34, in lb/day. It supports water and
wastewater concentrations issued in mg/L or micrograms per liter. A non-detect, a qualification
or insufficient evidence leaves the load unavailable. The report PDF identifies the source.
The worksheet is transient. The permittee decides whether this concentration, flow and factor
apply to the discharge and how to round and report the result.

US EPA’s 2017 permit ID0020214 for Idaho illustrates this calculation in Table 1, note 1.
It has separate rules for averaging and for results below detection limits. The permittee files the report.
[US EPA, 2017 Idaho permit, page 8, checked 2026-11-19](https://www.epa.gov/sites/production/files/2017-05/documents/r10-npdes-preston-id0020214-final-permit-2017.pdf).

The monthly concentration worksheet uses the collection month on the issued result. Across the
project’s current issued reports it groups the same named location, aqueous matrix and analyte.
A day with one eligible result uses its issued concentration. For a day with several eligible
grab samples, the permittee enters the flow at the time of each grab in million US gallons per
day (MGD). The worksheet multiplies each concentration in mg/L by its flow, sums those products
and divides by the sum of flows for that day. Each sampled day then has equal weight in the
monthly mean. The maximum is the highest daily concentration. Both calculations retain exact
values, including fractions for nonterminating decimals. The worksheet links to each issued PDF.

Flows must be positive for every grab on a day that needs weighting. This product choice prevents
a zero weight from silently omitting a grab. Each grab that needs a flow must have an issued
collection time and UTC offset so the permittee can match the measurement. A repeated lab
sample ID, a composite alongside another observation on the same day, a cross-day composite,
a non-detect, a qualification or incomplete evidence withholds both figures. Flows are transient.
If the issued sources change, the permittee checks the current series and enters the flows again.

US EPA’s 2024 eastern Gulf of Mexico general permit GEG460000 illustrates this calculation
for pollutants other than bacterial indicators in Part II.E.4(a, c) and II.E.7(c). Part V.B.20
of the same permit also describes weighting daily concentrations by daily flow across the month.
The worksheet implements the equal-day calculation and groups by the local dates on issued
reports. The permittee checks the applicable averaging rule, coverage, representativeness of
each measurement, units and rounding before filing.
[US EPA, permit GEG460000, pp. 99–102](https://www.epa.gov/system/files/documents/2024-03/geg460000-2024-finalsigned.pdf#page=99)
and [pp. 158–159, checked 2026-11-19](https://www.epa.gov/system/files/documents/2024-03/geg460000-2024-finalsigned.pdf#page=159).

### Client email notices

Added 2026-12-10. The laboratory can email its client users when samples are received, when a
receipt problem needs the client's decision, and when a report is issued or amended. All four are
off until the admin role turns each on (Client notice settings), and nothing is recorded while the
deployment has no email backend or no public web address (`EMAIL_BACKEND`, `PUBLIC_BASE_URL`). The
laboratory's email provider and operating policy remain its own choice.

- **Triggers.** Samples received: one notice per order and lab-local receipt day, however many
  samples arrive that day; the message lists the client sample IDs received that day as of sending.
  Receipt decision: a sample put on hold, at receipt or by a later disposition change; qualify and
  reject send nothing. Report issued: version 1. Report amended: a later version.
- **Recorded with the event, sent after it.** The notice is written in the transaction of the
  receipt, disposition change or release, one per kind, event and recipient, so a repeat or a
  concurrent request cannot add a second. The request then tries to send its new notices under one
  total time budget (`CLIENT_NOTICE_INLINE_SECONDS`, default 5, 0 turns it off); the first failure,
  the end of the budget, or a notice whose rows are locked by someone else (never waited for)
  leaves the rest waiting. A failed or slow mail server never fails receipt or release. The budget
  limits when a new message may start and the request's total wait for database locks; a mail-server
  operation already in progress may run to its own timeout, and a notice that could not be handed
  back stays claimed until the ten-minute limit, then goes out through the command. Each notice keeps its status,
  attempts, last error, the address used and times. A notice counts as sent only when the backend
  reports it accepted the message.
- **Claim before sending.** A sender locks the notice and its recipient, rechecks everything that
  decides delivery (kind on, recipient active, still of that client, has an address, not opted out;
  for a receipt decision, the hold it announced is still the sample's current hold), copies the
  address and marks the notice Sending, then sends outside any transaction and records the outcome.
  One claimant at a time: the request, the command and Send again exclude each other. An account
  change after the claim counts as after the send. Delivery is at least once: a claim older than ten
  minutes is taken again, so a message can arrive twice, either because the sender died mid-send or
  because recording the outcome of a message the mail server had accepted did not finish within its
  two-second allowance.
- **Retries are explicit.** The Client notices page (project manager and admin roles) lists notices,
  filters them, and sends a failed one again as an attributed action; `manage.py send_client_notices`
  sends what is pending or failed so a deployer can schedule it. There is no background worker.
- **Content.** The laboratory's name, the client's own identifiers (order reference, client sample
  IDs, report number and version), what happened and when in the laboratory's time zone, and a link
  to a portal page that needs sign-in and applies the client ownership rules. Never a result, limit,
  amendment reason, discrepancy text or attachment. Plain text only: the project has no email
  template pattern to follow.
- **Recipients (assumption, no owner policy).** The active portal users of the client who have an
  email address and have not switched that notice off for themselves on their Email notices page
  (stored with their per-account preferences). The list is chosen when the event commits and checked
  again when the message is sent: a user deactivated, moved to another client or opted out in
  between receives nothing and the notice is marked Not sent. No address typed on a client or
  contact record is mailed (the "receives reports" flag on a contact stays information only), and
  staff are not notified by email.

Deliverable and reporting targets for milestones 2 to 4. All are exploratory. A recipient accepts an EDD only against its own current specification and reference values, so no format here is claimed as accepted until tested against one named recipient's spec.

| Target | What it is | Notes |
|---|---|---|
| EQuIS-style four-file EDD | Sample, test, result and batch files zipped with a reference value file (EarthSoft lab guide, Oct 2024). Regulators publish their own variants, for example New York State DEC format v5, May 2024 | Not a generic CSV. Pick one recipient, use its spec and valid values, validate with its tools. Needs batch and QC detail, so the milestone 1 data model must keep them |
| Staged Electronic Data Deliverable (SEDD) | EPA XML format, Stage 1 results to Stage 3 raw data. Specification 5.2, March 2019 | Used in federal programs. Later, if at all |
| State formats | For example California GeoTracker EDF 1.2i | One at a time, on request |
| Discharge monitoring reports | Electronic since 2016-12-21 under 40 CFR Part 127, submitted by the permittee through the state or EPA system | The lab supplies results, usually not the filing |
| Water Quality Exchange | EPA XML or template upload | Mostly for monitoring programs, not routine lab work |

## Next: field custody, kits and equipment checks

Added 2026-12-01 at the owner's request, in this order: a mobile, offline chain of custody that
feeds sample receipt; its link to OpenBGA Lab Ops bottle orders and pickups; and equipment
calibration and use checks following OpenBGA QM LIMS. The [roadmap](../website/about/roadmap/index.html)
lists the increments and open decisions. This section holds the rules for those increments and records what has shipped.

### Field chain of custody

Implemented 2026-12-01: a client or an authorized intake user can print the paper custody
sheet for a specific submitted version before a field visit or shipment. The sheet uses the
frozen declaration, including its sample IDs, collection details, intended tests and declared
containers. The sampler can complete collection details and sign handovers on paper. As of 2026-12-02 the first successful request to download
each version saves its paper PDF and SHA-256. Both roles receive the saved bytes on later
downloads. Earlier versions acquire a copy from their frozen declaration on their next
download. Files downloaded before this feature may have used an earlier layout. Printing
leaves the electronic declaration, receipt and custody history unchanged.

For an accepted declaration with handovers, the client and intake staff can also download
a field custody record. This PDF pairs the frozen declaration with the signed-in sampler
actions and any custodian confirmation of a direct handover. It distinguishes pending,
confirmed and withdrawn transfers. A device observation keeps its local offset alongside
the time the laboratory recorded it. Each new action can produce a new copy. A later
download of an earlier copy returns the same bytes. The paper sheet stays unchanged.

As of 2026-12-04, a client can print a field worksheet for all samples on a draft or
returned shipment before submitting it. Every page identifies the shipment and its
editable revision, including the paper handover page. If the shipment changes before
download, the sampler reloads the submission to get the current worksheet. Printing
keeps the draft editable. Handwritten entries stay on paper.

For accepted portal submissions, the custodian records a reason when receipt changes a supplied
sample ID, matrix, sample source or type, collection type, collection start or end time, collector
or location. Staff can read the original and received values against the accepted version in the
submission history. Completing an undeclared collection detail requires no explanation. Physical
inspection and disposition follow the existing receipt workflow.

As of 2026-12-14, once the laboratory receives the first sample of an accepted portal submission,
the client can open Receipt copy from the submission and print it from the browser. For each
received sample, in declared order, it shows the declared sample ID, lab ID, receipt time, the
declared containers, each container the laboratory labelled with its preservation, recorded
condition and any planned bottle code matched at receipt, and the recorded custody seal,
preservation check, cooler temperature as read, coolant and disposition. Declared samples without
a receipt are listed as still expected. When staff later correct one of these observations or
change the disposition, the copy shows the current value with the value recorded at receipt struck
through, and lists each correction with its time but without its reason or author. The copy is
built from that explicit field list: the discrepancy description and disposition note written at
receipt, other staff notes, the thermometer, staff photos and staff names or contact details are
not shown. Another client's request is treated as missing. Reading or printing the copy records
nothing, and the accepted declaration and its paper custody sheet stay as submitted. Owner
decisions still open, with these defaults: the copy shows condition and disposition without the
discrepancy description; there is no issued PDF or client acknowledgement; custodian names and
staff photos stay off the copy. Samples that did not come from a portal submission have no copy.

Clients can declare the custody seal numbers on a shipment in the portal. Each submitted version
keeps its own seal numbers, including letters and leading zeros, and prints them on its paper
custody sheet. Intake staff compare the accepted version with the seals on arrival and record
the observed condition separately. An empty declaration leaves the condition for staff to inspect.

Implemented 2026-12-02: while online, a client sampler can name the browser they use for field
work. Its registration belongs to the signed-in account and the client at registration. Custodians,
project managers and laboratory administrators can find a registration and revoke it with a reason.
The server keeps who registered and revoked it and when. The sampler sees the revoked status on
their next visit from that browser. Clearing the browser cookie, letting it expire or using another
browser profile requires a separate registration. Staff can still find and revoke the old one.
As of 2026-12-03, samplers can add Field work to the home screen from the field pages.
The icon opens Field device while connected. The sampler signs in if prompted and checks the
registration in that window before preparing samples. A home-screen app can have its own
local storage. Samplers return to the same app or browser profile to send saved observations.
See [Chrome’s install criteria](https://web.dev/articles/install-criteria) and
[WebKit’s home-screen storage behavior](https://webkit.org/blog/14787/webkit-features-in-safari-17-2/#web-apps)
(checked 2026-12-03).

As of 2026-12-04, Field device shows whether the browser has granted persistent storage
for the site. An actively registered sampler can request it in the browser or home-screen app
they use for collection. The browser decides whether to protect local saves from automatic
eviction under storage pressure. Clearing site data still removes them. A declined request
leaves the normal collection and delivery workflow available.
See the [WHATWG Storage Standard](https://storage.spec.whatwg.org/#persistence)
and [WebKit’s storage policy](https://webkit.org/blog/14403/updates-to-storage-policy/)
(checked 2026-12-04).

From an active registration, a client sampler working online can continue any of their client’s
drafts by choosing a sample that has yet to be collected. They confirm who collected it, where,
and when, including the start and end of a composite. The collection form starts with the laboratory
time zone. Samplers can select the site’s time zone and enter the times they observed there. If the clock showed a time twice, they choose
the applicable UTC offset for each affected entry. The collection history retains the named
zone alongside the recorded instants. As of 2026-12-04, a sampler can choose the first or
second occurrence on an open collection form while disconnected. Each end of a
composite has its own choice. Saving on the device preserves the choice for printing
and delivery. If the browser cannot resolve the site time, the sampler can save the
unfinished entry and choose an occurrence when connected. The server checks the selected
instant against its rules for the site time zone before recording collection.
When the client submits a version, the declaration uses the field record’s named time zone
to freeze the local time and UTC offset for each matching collection instant on that sample.
Both ends of a composite must match. Intake staff see those values in the selected version,
and clients and staff see them on its paper custody sheet. Samples entered only in the portal
and samples whose times have since been edited to different instants use the laboratory time
zone. Previously submitted versions keep the times originally frozen. Receipt compares the
underlying instants, so a difference in display zone alone requires no correction reason.
The actual time replaces the optional planned date on the same sample. Before recording collection, the sampler can check the declared matrix, sample source, field
designation and grab or composite collection type. The plan also shows the requested tests with their method versions and units, field notes, and declared container quantities
and preservation. A missing preservation entry is shown as unspecified. Recording collection
requires at least one requested test. If it is missing, the sampler can edit the draft sample
and return to collection. Its intended tests and declared containers stay linked. The
change history identifies the sampler and device. A changed draft needs a fresh review before
saving. Sending the completed shipment is a separate action.

As of 2026-12-06, a registered client sampler can review a whole draft while connected and
send it to the laboratory once every sample has its actual collection time, collector and
location. A composite also needs its start time. Samplers can submit a draft completed by
colleagues for the same client and review details entered in the portal. The action uses
the reviewed draft revision and the usual project, test and container checks. It freezes
one submitted version with the sending account and registered browser. Intake staff can
see the version and browser in the submission history. If confirmation is lost, the same active registration can confirm its latest submitted version
even after staff have accepted or returned it. The portal also continues to support planned submissions
before collection. Staff acceptance, physical receipt and signed handovers are separate steps.
If the online form loses confirmation, the sampler can resend the same entry from the same
registered browser. The original collection and its draft revision are recorded once. A retry
with different details is refused, including a change of named zone that describes the same
instant. Staff can compare both entries in the submission history after the draft is sent.
A browser that has been revoked cannot submit a retry.

As of 2026-12-03, a registered client sampler can open a planned sample online and save
unfinished collection details on that browser during a disconnect. After closing the form,
they can sign in with the same account and registration to recover the entry once online.
The saved entry keeps the delivery identifier and draft revision from the original form.
When the browser can resolve a site time to an instant, Save on this device checks it
against the device clock. For a composite with both instants known, the end must be at
or after the start. The check uses the selected occurrences when the site clock repeats
an hour. A sampler can correct the flagged time in the open form. An earlier saved copy
remains available. When the browser’s time zone rules show that the site clock jumped
past the entered time, the sampler must correct it or leave it blank to save the other
observations. If the browser cannot read the zone, the sampler can still save an
unfinished entry for the laboratory to check on delivery. The laboratory uses its own clock when it records a collection online.
A local save creates no laboratory record. On reconnection, the server checks whether it
already received the same collection. A sampler can send saved samples from one draft in
any order. If the draft revision has advanced, every intervening revision must have a
collection receipt from that registration for another sample in the same shipment. The
history preserves the revision the sampler opened and the revision advanced by each
collection. A portal edit or another registration’s collection requires a fresh review. The laboratory can set the time allowed for
new local saves after sign-in, with a default of seven days. Expiry preserves existing
entries. From the open form, the sampler can print the last saved observations while
disconnected. The copy identifies the sample and shipment, preserves the entered site times
and time zone, and marks delivery as unconfirmed. As of 2026-12-03, each new local save keeps the matrix,
source, field designation and collection type from the plan the sampler used. Its printed copy
also lists the requested tests with method versions and units, the declared containers with quantities
and preservation, and the field notes as they appeared when first saved. Editing observations or
revising the draft preserves that original plan on the copy. The sheet distinguishes blank declarations
from details unavailable in older saves.

The collection plan also shows the shipment’s carrier or tracking reference, declared cooler
or package count, and declared custody seal numbers. A sampler can read them on a prepared
form while disconnected. The first local save keeps those values with the sample for printing
in the field or after reconnecting. A later change to the shipment leaves the saved declarations
intact. Older saves identify the original shipment declarations as unavailable.

As of 2026-12-05, the collection plan also shows the sample’s planned collection date and the
shipment instructions. Samplers can read both on a prepared form while disconnected. The
saved collection sheet keeps the date and instructions from the first local save, alongside
the actual observations. It distinguishes a blank declaration from information that an older
save did not capture. Samplers still enter the actual collection time at the site.

Each local printout includes a separate handover page identifying the sample and shipment.
It repeats the saved declarations. If a carrier reference or seal list would crowd the space
for handwriting, the handover directs the reader to the full entry on the collection copy.
At the transfer, the parties can write the containers and quantities, condition and seal numbers,
their names and organizations, signatures, local times and time zones or UTC offsets. For a
common carrier, the sampler records the carrier and tracking number. The handwriting stays on
the paper copy. Laboratory receipt is a separate staff action. Printing leaves the entry on the device.
After reconnecting, samplers can also print directly from Saved collections on Field device
or Planned samples. The saved sheet remains available when a sample has been removed or its
shipment has closed, provided the shipment still belongs to the client. Each print from the list
requires the original active registration and a fresh check that the laboratory has no delivery
under the saved identifier. The check uses record identifiers and the saved draft revision;
the observations stay on the device.
Samplers can prepare selected samples from Planned samples before leaving coverage.
As of 2026-12-06, they can also prepare a single draft shipment from its portal detail page.
The shipment lists all its outstanding samples together, including those with no requested tests.
One action loads the collection form for each eligible sample at the displayed draft revision.
Each ready form is marked individually, so the sampler can check coverage and retry an
interrupted preparation before leaving. Samples that need a test stay visible for follow-up.
As of 2026-12-07, a sampler can close the preparation tab and open Field work from the
home-screen icon or its launch address while disconnected. The offline list shows samples
prepared in that browser under the current sign-in and registration. The sampler can open a
plan, enter observations and save on the device. The prepared sample list marks each sample
with observations saved on this browser. Delivery remains unconfirmed until the sampler
reconnects and checks with the laboratory. Reading or editing a local copy requires
the original offline period to remain open. A page that could only prepare a form for the
current tab says so before departure. The browser must retain the sign-in and site data
until the sampler returns. Signing out or switching accounts closes access to those plans.
As of 2026-12-08, a sampler can mark a complete local collection ready to send. The form
checks the collector, location and site time, including the start time for a composite and
the chosen UTC offset at a repeated time. Saving an entry as a draft clears its ready mark.
After reconnecting, the sampler can send a marked sample directly from Saved collections on
Field device, Planned samples or Prepare shipment. The action sends the selected saved copy
after checking its registration and draft revision. If confirmation is lost, the sampler can
check the entry again. Confirming one sample leaves the other saved collections available.

A sampler can also queue a completed sample for automatic delivery from the collection form.
Field device, Planned samples and Prepare shipment send queued observations one at a time
while the page is visible and connected under the sign-in that queued them. Each send uses
the saved observations and draft revision. A draft or a manually marked sample waits for the
sampler to send it. Either local save action can withdraw a queued sample before dispatch.
After a new sign-in or an interrupted delivery, the sampler can check the saved entry and
send it manually if needed. Expiry leaves saved observations available for authenticated recovery.
Browsers that support Web Locks coordinate automatic delivery across tabs. Other browsers offer manual delivery. Submitting the completed shipment for laboratory review is a separate decision.
A registered sampler who opens Prepare shipment while connected can keep the tab open
and consult the full draft after losing signal. Shipment instructions, collected samples
and samples still missing tests appear together at the revision and load time shown.
The declaration reflects details the laboratory had received at that time. Samplers
reconnect to edit the draft or submit it for review. Choosing Prepare shipment for offline
use also saves the whole declaration for reopening from Field work in the same registered
browser. A draft can be prepared even if it has no samples eligible for collection.
The offline copy identifies the loaded revision and time. Its availability follows the
same sign-in and offline period as the prepared samples. When a connected field check
confirms the draft has changed or is no longer available, the browser retires its
saved declaration. Enrolling staff samplers remains
planned.

As of 2026-12-14, a registered client sampler can start a sample that nobody planned in the
portal. While connected, the sampler prepares any of the client's active projects (the projects
the portal offers for a new submission) on New collections. Preparation stores, for the current
sign-in and registration, the project with the test, container type, preservative, sample type,
matrix, source and time zone choices the portal offered at that time, and shows when they were
loaded. Without signal, Field work lists the prepared projects. The sampler enters a sample ID,
field designation, matrix, source, named location, collector, grab or composite times in the
site's time zone, intended tests and containers with quantities and preservation, and saves the
entry on the device under an identifier made there. The device checks the same entries the portal
requires, flags a source or test outside the matrix, a time later than the device clock or skipped
by a clock change, and a composite start after its end. The entry can be reopened and changed
after closing the app during the same sign-in and offline period. While connected, Field device
and New collections list the browser's saved entries for that registration after a registration
check that sends no observations. Expiry, a new sign-in or another account closes the prepared
projects and leaves saved entries on the device; revocation clears them on the next contact.

As of 2026-12-15, the sampler can send each saved new collection from Saved new collections on
Field device or New collections while connected, from the registration that saved it, including
an entry saved under an earlier sign-in. The server checks the entry again as the portal checks a
new sample (active project of the sampler's client, tests still offered and matching the matrix,
source within the matrix, local times valid in the named zone with the chosen occurrence and not
in the future, composite order, containers) and, in one transaction, creates the submission with
the sample, the collection keyed by the device's delivery identifier with its site time zone and
delivery clock, and one submitted version marked as sent from that browser. Its chain of custody
reference is the submission number, since no paper reference exists yet. Intake accepts and
receives it as any portal submission; laboratory IDs and the first custody event come at physical
receipt. The same identifier with the same content returns the existing submission. With
different content, the original version stays unchanged and the attempt is recorded once for
intake to compare in the submission history. A refused send records nothing and leaves the entry
and its reasons on the device.

**Field labels for a new collection.** Intake can issue up to 200 unused bottle numbers
per sheet for one client. Issuance identifies the staff member and time without creating
a sample or starting custody. Each label carries the same readable and Code 128 value,
for example `FLD-000012-003`. Reprints omit assigned numbers. An offline save does not
reserve a number, so staff check for labels in the field before reprinting.

A registered sampler may leave the bottles hand-labelled or record one field label per
physical bottle in container order. The prepared form can scan a label with the camera
offline. The sampler can also type codes or use a keyboard scanner. The saved copy and
local printout group the numbers by container and preservative. At delivery the laboratory
checks the whole list for duplicates, client ownership, issued range and prior assignments.
A refusal leaves all observations and any photo on the browser. Concurrent claims can
commit only once. An unchanged retry returns the original shipment.

A field label stays assigned to the original collection even if the submission is returned
and a sample is removed. While editing a returned sample, the containers, preservatives
and their order stay fixed. The submitted version, paper sheet, handovers and receipt
carry those codes. Intake can scan a field label to match it to the received container
and retain its link to the laboratory label. A field label has no draft revision.
A label download for an assigned bottle keeps its code and says FIELD COPY.
Use that copy only to replace the label on the original bottle.

Preparation and save times on these pages are shown in the laboratory's zone.

As of 2026-12-07, a registered client sampler can record a common-carrier dispatch while
connected, at the time the bottles change hands. The laboratory must have accepted the
shipment. The sampler selects the bottle codes from the accepted declaration, identifies
the carrier and tracking number, describes the bottle condition and can enter observed
seal numbers. Each selected bottle must belong to a collected sample still awaiting
receipt on an open order. Receiving an expected sample closes dispatch for its bottles.
If staff received a sample directly on the same order, the check also matches its original
or current client sample ID to the accepted declaration. A bottle can appear in only one dispatch. The client and intake staff can read
who handed over which bottles, from which registered browser and at what server time.
The record belongs to that declaration version. The stored paper custody sheet continues
to show the declaration as submitted. Staff record physical receipt separately.
At expected-sample receipt, intake staff can match a carrier and tracking number to the
bottles from this sample in each dispatch. When every declared bottle has a code and
all went to the same carrier, Relinquished by starts with that carrier’s name. Staff
check it against the handover paperwork and can enter a different party. A partial
dispatch, multiple carrier names or an older plan without bottle codes requires manual
entry. The receipt custody event records the value staff confirm. As of 2026-12-09, the
receipt form also shows the bottle condition and seal numbers recorded at each matching
handover, with downloads of its original photos. Those observations and photos belong to
the whole dispatch, which can include other samples. The custodian records the condition
of the bottles and seals observed on arrival.
As of 2026-12-08, a sampler can open the dispatch form on a registered browser before
leaving coverage and save the handover on that device when the bottles change hands.
The saved observation includes the device’s time and UTC offset and survives closing
the tab. After reconnecting, the sampler can send it from Field device using the same
account and registration. On first delivery the laboratory checks every bottle again. If a bottle
was received or dispatched in the meantime, the sampler keeps the observations for
reconciliation. Sending the same saved handover again after a lost reply confirms the
original event and its timestamps. Client and intake staff can see when the sampler
saved the handover and when the laboratory recorded it.

As of 2026-12-09, a registered client sampler can record a direct handover to laboratory
intake while connected. The action covers all planned bottles of one collected sample on
the accepted shipment, within the existing limit of 20 physical containers per sample
receipt. The sampler checks the codes and records their condition and any observed seals
when the bottles change hands. The laboratory keeps the account, registration, accepted
version and time with that observation. A sample already received, handed over directly
or partly dispatched by carrier is ineligible.

During physical receipt a different signed-in custodian can confirm that they received
those bottles directly from the recorded sampler. They match each planned code to a
physical container and enter its condition. The linked records show both people,
their observations, the receipt time and assigned laboratory labels. If the bottles or
delivering party differ, intake can record the actual receipt and discrepancy without
confirming the direct handover.

As of 2026-12-10, a sampler can prepare a blank direct handover form for each eligible
sample before leaving coverage. After closing the tab, the sampler can reopen Field work
offline on the same registered browser during the same sign-in and choose the client
sample ID, shipment and accepted version. Preparation records no transfer. The form shows
which bottles were available when it was prepared. Saving at the time of transfer keeps the full bottle list, condition,
observed seals, device time and UTC offset on the registered browser. After closing the
tab, the sampler can reconnect with the same account and send the entry from Field device.
The laboratory rechecks the accepted sample and its bottles. A conflicting dispatch or
receipt leaves the observations on the device for reconciliation. Retrying an identical
delivery confirms the original event. Both parties can see the device time and the time
the laboratory recorded the handover. The custodian confirms physical receipt against
the handover minute, even if the sampler sent the entry later.

As of 2026-12-15, two active portal accounts of the same client can record a transfer
while connected, each on their own registered browser. The sender selects the receiving
sampler and bottles available for carrier dispatch on an accepted shipment. The receiver
confirms the entire list while the bottles are still available. Each records the condition
and any seals. The client and intake staff can see both names, browsers, times and
observations. Until confirmation the sender can withdraw with a reason. All observations
remain with the accepted version. Neither the version nor the stored custody sheet changes.

The last confirmed receiver for each bottle appears at carrier dispatch, direct handover
and receipt. Another sampler can still hand over the bottles. An unconfirmed transfer
does not change the last receiver.

On an accepted shipment both samplers can instead prepare a transfer before losing
coverage. Each registers their own browser, saves handing over or receiving the bottles,
names the other sampler and records the condition and observed seals. The device keeps the
observation, its UTC instant and the local offset through tab closure. After reconnecting
each signs in as needed and sends their own entry. An unchanged retry can confirm an
earlier delivery even after laboratory receipt.

Either entry can arrive first. A pair requires the same accepted version, the same two
accounts in the same roles, separate registered browsers and exactly the same bottle codes.
There is no maximum interval between the observations. The laboratory records its own
time for each delivery and preserves both accounts of the condition and seals. Until the
pair matches, each entry stays visible as unpaired for intake to compare. The last
confirmed receiver changes only on the second matching delivery. Connected confirmation
and withdrawal apply to a connected handover. Saved entries are compared only with
other saved entries. Receipt, cancellation or handover to a carrier or intake prevents a
new transfer of those bottles. A refused entry stays on the device for follow-up.

A sampler can print their saved direct handover from the open form, including offline
within the sign-in period. The local copy identifies the shipment, accepted version,
COC, sample, sampler and registered device. It preserves the bottle codes, device time
and UTC offset, condition and observed seals. If a photo was saved, the sheet names its
subject. It marks delivery as unconfirmed. The receiving custodian confirms physical receipt separately. After reconnecting, the sampler
can print from Saved direct handovers while the accepted sample is accessible to their
account and the laboratory has no matching delivery from that browser. This also lets
intake and the sampler compare an unsent entry with a conflicting receipt.

As of 2026-12-09, the sampler can choose Prepare dispatch for offline use while
connected. A ready dispatch can be reopened after tab closure from Field work on
the same registered browser during the same sign-in and offline period. It shows
the accepted version and when the laboratory supplied the eligible bottle list.
The sampler fills in a fresh handover when the bottles change hands. If the browser
can only keep the form in the open tab, it tells the sampler to keep that tab open.
Bottles can be received or dispatched elsewhere after preparation. The laboratory
checks their eligibility when the sampler sends the saved handover.

As of 2026-12-09, samplers can print a local copy of a carrier handover after saving
it on the device. The open dispatch form can print without signal during its offline
period. Back online, the sampler can print a saved entry from Field device using the
same account and registration. The copy identifies the shipment and accepted version,
the bottles handed over, device time and UTC offset, carrier, tracking, condition,
observed seals and any saved photo type. New captures keep the sampler and registered
device names for the local copy. Earlier saves mark missing names as unavailable.
The sheet identifies delivery as unconfirmed. A connected print checks access to the
shipment version and whether the laboratory already has that delivery identifier.
Printing leaves the saved entry available for delivery or reconciliation.

On Record carrier dispatch, a sampler can add bottles one at a time by scanning their
planned labels with the device camera, including when the open form loses its connection.
The form checks the code against the eligible bottles it loaded for the accepted version.
A successful scan adds the bottle to the current selection or to the list of codes on a
larger shipment. A repeated or unavailable code leaves the other entries in place. The
sampler checks the printed revision and bottle details before recording or saving the handover.

The sampler who recorded a carrier dispatch or a direct handover to laboratory intake
can attach a photo of a bottle label, custody seal or cooler from the original active field
browser while connected. For a direct handover, the receipt form shows the photos for
that sample and accepted version alongside the sampler’s observations.
The submitting client and intake staff can download the original files from that handover,
including after physical receipt. The upload time is recorded separately from handover time.
The browser computes SHA-256 over the selected file. The laboratory confirms an attachment
only when the original bytes match that checksum. Resending the same file and photo type to
the same handover confirms the existing attachment. Each handover accepts up to six still
JPEG or PNG files of up to 10 MiB and 16 million pixels each. These are application storage
limits. A sampler can also save one original photo on the device with a carrier handover
or, as of 2026-12-10, a direct handover to laboratory intake. Its type, original bytes and
checksum stay with the saved observations through tab closure. After reconnecting, the
sampler sends the entry from Field device. The laboratory checks the bottles and the photo
and records them together. If confirmation is interrupted,
sending the same entry again confirms the original handover and attachment. A refusal leaves
the entry on the device for follow-up. The photo counts toward the six for that handover.

As of 2026-12-15, once a field collection has reached the laboratory, the sampler who recorded it
can attach photos of the sampling point, the sample or a bottle label from the same active
registered browser while connected. This covers the collection of a planned sample and a new
collection sent from the field, on a draft and after sending. The checks are those of handover
photos. A collection can have up to six still JPEG or PNG files, each up to 10 MiB and 16 million
pixels. The laboratory stores the original and checks its SHA-256 against the browser’s value.
Sending the same file and type again confirms the existing photo. The time a photo
reached the laboratory is recorded apart from the collection time, so a late photo shows as
late. A photo changes nothing in the recorded observations, a submitted version or its stored
custody sheet, and can carry embedded details such as the camera position, which are kept. The
client sees each collection's photo count on the shipment in the portal and downloads the
originals. Intake staff see them with the collection in the shipment history and under the
sampler's field data on the receive page. Staff photos at receipt stay a separate record.
Stored-file verification and upgrade notes count them as Collection photos.

With or without signal, a registered sampler can save one of those six photos on the device
with a planned sample or a collection started in the field. The local copy and printout name
the subject and distinguish a save from a confirmed delivery. A full browser can still save
the observations once the sampler clears the photo and makes enough room. Delivery records
the collection, original file and audit events together. The subject and SHA-256 must match
on a retry. A refusal leaves the observations, photo and reason on the device. The planned
queue still sends one sample at a time. The sampler sends a new collection individually.

Delivery: an installable web app served by this application at its own path, sharing its
accounts, roles, audit trail and deployment. It is the one place where the application works
offline (see Architecture); the server stays the system of record. Not chosen: native iOS and
Android apps or a cross-platform wrapper (React Native, Flutter, Capacitor). They add code bases
or a JavaScript build toolchain the project does not have, a store account and review for each
release, and app store usage terms that the FSF held in 2010 to conflict with the GPL family,
including the AGPL, so every contributor's consent would be needed for an added permission.
Current store terms were not reviewed.

Browser capabilities reviewed 2026-12-01, with barcode lookup updated 2026-12-06, offline launch updated 2026-12-07 and offline handover photos updated 2026-12-09.

| Fact | Consequence | Source |
|---|---|---|
| Safari deletes script-writable storage of a site not used for 7 days of browser use. Home-screen web apps keep their own count and are not meant to lose first-party data | Samplers install the app to the home screen; the app asks for persistent storage and sends records at the first chance | [WebKit, 2020](https://webkit.org/blog/10218/full-third-party-cookie-blocking-and-more/); [WebKit storage policy, Safari 17](https://webkit.org/blog/14403/updates-to-storage-policy/) |
| A service worker can handle navigation and serve previously cached resources after a tab has closed | Field work first requests its launch page from the laboratory. On connection failure, it can open a public offline page and read prepared samples, shipment declarations, carrier dispatches and direct handover forms for the current registration and sign-in | [W3C Service Workers draft, 2026-11-23](https://www.w3.org/TR/2026/CRD-service-workers-20261123/) |
| The browser can signal a connection even when the laboratory is unreachable | Opening or returning to a visible field page lets the browser check with the laboratory. A queued sample stays on the device until the laboratory confirms its delivery | [WHATWG HTML, browser state](https://html.spec.whatwg.org/multipage/system-state.html#browser-state) and [page visibility](https://html.spec.whatwg.org/multipage/interaction.html#page-visibility) |
| Web Locks can grant one tab at a time access to a shared resource | Field pages take turns sending queued samples from the same registration | [W3C Web Locks](https://www.w3.org/TR/web-locks/) and [WebKit’s Safari 15.4 release notes](https://webkit.org/blog/12445/new-webkit-features-in-safari-15-4/) |
| Safari and iOS Safari do not support Background Sync | The app sends when it is open and connected and shows what is waiting; no record depends on background sending | [MDN browser compat data](https://raw.githubusercontent.com/mdn/browser-compat-data/main/api/ServiceWorkerRegistration.json) |
| Supported barcode formats depend on the browser and platform | Planned bottle lookups prefer the native Code 128 reader and include a local decoder for browsers without it. Typed entry and keyboard scanners also work | [WICG Shape Detection, consulted 2026-12-06](https://wicg.github.io/shape-detection-api/#barcode-detection-api) |
| Camera and geolocation need a secure context and the person's permission; position accuracy is reported in metres | Field pages that host a registered sampler’s collection form allow same-origin geolocation. Planned samples, shipment preparation and Field work offline also allow same-origin camera access for bottle lookup. The carrier dispatch form permits the camera when the accepted version has bottles available to hand over. | [MDN getUserMedia](https://developer.mozilla.org/en-US/docs/Web/API/MediaDevices/getUserMedia); [MDN accuracy](https://developer.mozilla.org/en-US/docs/Web/API/GeolocationCoordinates/accuracy) |
| A secure page can compute SHA-256 with Web Crypto | The browser hashes the original photo for online attachment and locally saved handovers and collections | [W3C Web Cryptography API, digest](https://www.w3.org/TR/webcrypto/#SubtleCrypto-method-digest) (checked 2026-12-08) |
| IndexedDB can store a file or blob as a record value | A handover or collection can keep the selected image bytes with its observations when the capture tab closes | [W3C Indexed Database API, values](https://www.w3.org/TR/IndexedDB-3/#value-construct) (working draft, checked 2026-12-09) |
| `Clear-Site-Data` is supported on current Safari and Chrome for Android | Revoking a device clears its stored data at its next contact; a device that never reconnects keeps what it held | [MDN browser compat data](https://raw.githubusercontent.com/mdn/browser-compat-data/main/http/headers/Clear-Site-Data.json) |

Rules:

- **Who and how long.** A sampler signs in online with the normal sign-in, including two-factor
  where the laboratory requires it, and registers a named device staff can see and revoke. Staff
  need a new field sampler role; client users act only for their own client's projects, under the
  ownership checks client submissions already use. A device works offline for a period the
  laboratory sets (default 7 days). A client sampler can continue a draft portal submission of the
  same client instead of starting another; a submitted one is never reopened. After it, the app keeps its records and refuses new ones until
  the sampler signs in again; it never discards an unsent record because time ran out.
- **On the device.** Unsent and recently sent custody records, and for the offline period the
  sampler's projects, tests and container and preservative lists. No results, reports, invoices or
  other clients' records. The application relies on the device's own encryption and screen lock
  and says so in the operator help.
- **Sending.** Each record and event has an identifier made on the device. The server stores a
  record whole or not at all, in one transaction with its audit events. The same identifier with
  the same content returns the stored record; with different content it is refused and kept for
  staff. Nothing sent from the field overwrites a laboratory record. A submitted field record is
  frozen; a later change is a correction with a reason. A saved collection or a handover to a
  carrier or directly to intake can carry one photo. The sampler can attach more photos to either
  recorded handover, or to a recorded collection, one at a time. Each counts when its stored bytes match the SHA-256
  the device computed.
- **Time.** From 2026-12-04, the first successful delivery of a field collection can record
  the browser's dispatch time and UTC offset alongside the server's receipt time. After the
  shipment is submitted, intake staff can compare those timestamps to the millisecond. For a
  collection saved offline, dispatch happens when the sampler sends it after reconnecting.
  The difference includes travel time across the network. Resending preserves the first
  comparison. Older records and browsers that supply no usable clock reading show the
  comparison as unavailable. Collection time and time zone are declared by the sampler; footnote 4 of Table II
  starts the holding-time clock there (end of collection for a composite).
  As of 2026-12-05, a registered sampler can check the device clock from Field device while
  connected. The browser compares a fresh server timestamp with its own clock over the round
  trip. It shows a range for the difference because the server read its clock sometime between
  the request and the reply. The estimate includes a 100 ms allowance at each end for browser
  timer rounding. A range spanning zero leaves the direction uncertain. On Record collection,
  the sampler can run an optional check for that sample. A local save keeps the check across
  a disconnect. The first successful delivery records the check with the collection. After
  submission, intake staff can read the UTC check time, estimated difference and round-trip
  duration in the shipment history. The estimate applies to the time of the check.
  At receipt, the custodian must confirm the collection time against the field record if the
  entire estimated range was more than the laboratory’s limit ahead or behind (default five
  minutes). The check must belong to that sample and match the collection times in the accepted
  declaration, including both ends of a composite. A range that touches the limit or a delay
  sending the collection does not trigger confirmation. The receipt records the staff member,
  time, supporting check and limit used. Staff enter any correction separately with a reason.
  Position timestamps come from the device clock.
- **Becoming a pre-logged sample group.** The server creates a client submission in Submitted
  status with its samples, containers and frozen snapshot, marked as sent from the field app with
  the device and sampler, and a field custody log of collection and hand-over events. It creates no
  laboratory sample, laboratory ID, receipt or laboratory custody event. Staff accept it (which
  creates the empty order) and receive each sample on the prefilled receipt form, as for a portal
  submission (`commercial/submissions.py`). The relinquishing party on the receipt custody event
  is prefilled from the last field hand-over.
- **What the custodian confirms.** Never taken from the device: time received, cooler temperature
  as read with thermometer and coolant, seal condition compared with declared seal numbers, each
  container's presence (by scan from the labels increment) and condition, preservation checks at
  receipt, discrepancies with dispositions, and the tests to run. Field values arrive marked as
  declared; a change needs a reason and leaves the field record unchanged. This follows SW-846
  Chapter Nine 9.2.2.7 (reconcile labels and seals against the custody record) and EPA
  815-R-05-004 Chapter IV 6.2 and 6.4 (record arrival temperature; verify paperwork,
  preservatives, containers and holding times or reject).
- **Field readings and preservation.** Implemented 2026-12-10. A registered client sampler can add
  field readings and field preservation steps to a sample on its collection form, including a
  prepared form used offline. Each reading is one of pH (pH units), temperature (°C or °F),
  residual chlorine (mg/L), dissolved oxygen by probe (mg/L or % saturation) or conductivity
  (µS/cm or mS/cm). It keeps the value exactly as typed (one strict grammar, checked the same way offline
  and on the server: an optional sign, ASCII digits 0-9 and an optional fraction with digits, no
  exponent, at most 40 characters, 14 integer digits and 10 decimal places, trailing zeros
  allowed; anything else is an inline error rather than being rounded or reinterpreted). Before any
  check, the offline form and the server prepare the typed text identically: leading and trailing
  spaces and tabs (U+0020, U+0009) are removed and nothing else, so a no-break space or a
  zero-width or byte-order character is an error and never silently dropped; an empty result means
  no reading was entered; every limit counts the prepared text, so padding of any length around a value is
  never an error and is never kept. Instrument and preservative text are prepared the same way. The
  saved copy on the device, its printout, the recovery check and the delivery hold the prepared
  text, never the padding; the controls enforce no maximum themselves. The text is kept as prepared, the unit, the time measured (in the
  collection's site time zone, with the same repeated-time choice as the collection time) and the
  instrument as free text, because equipment records are staff-only. A sample has at most one
  reading of each parameter. The sampler can also record the time of field filtration, and the
  time a preservative was added with what was added. The data is stored in the collection's
  audit event, delivered and retried exactly like the collection (stored once; a different record
  under a used identifier is refused and kept for staff, each distinct refused payload once) and
  frozen when the submission is sent. If the client corrects the collection time after delivery and
  before sending, the observations still go into the version, labelled with the collection time they
  were recorded against and stating that any 15-minute note was evaluated against that original
  time; the original collection event is not changed. Once sent, PostgreSQL refuses any change to a
  submitted version's payload or identity and any deletion (only the laboratory's review decision
  is written afterwards), so what intake reads at receipt and on the custody sheet is what was
  sent. Intake staff see it in the shipment history, the
  declared samples, the paper custody sheet and at receipt; the sampler sees it in Review shipment.
  It is labelled as the sampler's field data. It is never copied into results, result revisions
  or reports and creates no test result, and it does not change holding-time calculation.
  The 15-minute warning, read from the eCFR text of 40 CFR 136.3 Table II on 2026-12-10 (current
  to the 2026-12-08 issue): the Table II rows for Hydrogen ion (pH), Temperature, Chlorine, total
  residual and Oxygen, Dissolved by probe say "Analyze within 15 minutes"; footnote 2 says to
  preserve each grab sample within 15 minutes of collection, except where Table II or the method
  says otherwise; footnote 7 says to filter grab samples for dissolved metals within 15 minutes of
  collection and before adding preservatives, and an automatically collected composite within 15
  minutes after completion of collection; footnote 24 and the Orthophosphate row say to filter
  within 15 minutes of collection. The Specific conductance row has no 15-minute step. The app
  therefore warns, and never refuses, when a pH, temperature, residual chlorine or probe dissolved
  oxygen reading, a field filtration, or a preservative added to a grab sample is recorded more
  than 15 minutes after collection, or after the end of a composite. Exactly 15 minutes does not
  warn. The elapsed time is the real time between two instants, so a clock change counts correctly.
  Not extended beyond the text: conductivity is not watched; preservation of a composite is not
  watched (footnote 2 sets no composite limit after collection); the order "filter before
  preservative" is not checked; and the residual chlorine warning is for total residual chlorine,
  the Table II parameter. The app knows neither the analysis nor the method, so every warning
  states its basis conditionally and stays advice. A pH, temperature, residual chlorine or probe
  dissolved oxygen note says Table II lists that parameter as analyze within 15 minutes for an
  analysis under 40 CFR 136.3. A grab filtration note says that if the filtration was for
  dissolved metals or orthophosphate, footnotes 7 and 24 set 15 minutes of collection. A composite
  filtration note says only that, for dissolved metals in a composite collected with an automated
  sampler, footnote 7 sets 15 minutes after the end of collection, and says nothing about
  orthophosphate. A grab preservation note says that if this was preservation of a grab sample,
  footnote 2 sets 15 minutes of collection, except where Table II or the method for the parameter
  says otherwise. Each note ends by saying to disregard it for any other analysis. The sampler sees the
  warning beside the time while typing, also offline. The warning as the server worked it out is
  saved with the record and shown to intake staff as advice to weigh at receipt. Source:
  [40 CFR 136.3](https://www.ecfr.gov/current/title-40/part-136/section-136.3), Table II and
  footnotes 2, 7 and 24.
- **Signatures.** A hand-over is the signed-in person's attributed action stating who relinquished
  or received which containers, when and in what condition. The planned option for a person
  without an account is a drawn signature kept as an image with their typed name.
  A common carrier does not sign; carrier and tracking are recorded (EPA Region 4 FSBPROC-005-R6,
  2.5.1.5). CROMERR (40 CFR 3.1(a)) applies to documents submitted to EPA or an authorized program,
  such as a discharge monitoring report; a chain of custody a laboratory keeps is not such a
  submission. Programs that require original signatures, such as EPA's Contract Laboratory
  Program (Sampler's Guide 2020, section 4.3), get a printed copy to sign. The product makes no
  claim that a drawn or attributed signature satisfies any program.
- **Labels.** As of 2026-12-05, a client can download planned bottle labels for a draft or
  returned shipment from its Samples panel. Each planned bottle gets a label with its PLN or KIT code
  and the draft revision. A preprinted FLD label keeps its code without a revision. Online, a registered client sampler can type or keyboard-scan the complete
  code in Planned samples to find the uncollected draft sample. The lookup checks that the
  numbered bottle exists in the current plan and shows its draft revision. The sampler compares
  that revision with the one printed on the label before using it. If the browser goes offline
  with Planned samples open, the same bottle code opens a matching form prepared in that tab.
  On the shipment preparation page, a typed or keyboard-scanned code opens the matching
  prepared sample from that shipment, with or without a connection. A connected scan checks
  the current plan before opening the live form. If the connection drops, the sampler can
  use the prepared copy. The sampler compares the printed label with the prepared revision.
  An unknown or unprepared bottle leaves the other plans available. On Planned samples,
  reconnecting restores the search across the client’s draft shipments.
  As of 2026-12-06, a registered sampler can select Scan with camera from either lookup.
  Both pages include a Code 128 reader for browsers that lack native detection, so a sampler
  can start their first scan after the prepared page loses its connection. A single planned
  bottle label runs the same search as a typed code. As of 2026-12-07, opening Field work
  offline after closing the preparation tab also lets the sampler enter or scan a full code.
  The lookup opens a plan if it includes the full code and was prepared for the current sign-in
  and registration on that browser. The sampler can still choose from the list after a
  miss or when a plan has no bottle codes. The camera preview stays on the device. The sampler
  checks the printed draft revision against the prepared plan. If the shipment changes before
  download, the sampler reloads it to see the current plan. The connected and prepared collection
  forms show the codes by container description so the sampler can match the bottles at the site.
  The saved collection sheet retains the codes from the first local save. Older copies identify
  unavailable codes.
  Bottle numbers follow the order and quantities in the plan. A change to the bottles can
  reassign a number, so samplers match the revision as well as the code. The draft field worksheet lists the same codes by container group.
  Each new submitted version freezes the codes and the draft revision they came from. Its paper
  custody sheet identifies both the declaration version and the draft revision. Recording collection
  advances the revision even when the bottles stay the same. If the printed label has an earlier
  revision, the sampler and intake staff reconcile its container details with the submitted plan. Older declarations only
  show the details they recorded.
  As of 2026-12-06, the custodian can enter the planned code observed on each bottle at physical
  receipt. The accepted declaration supplies the list for that sample. The custodian checks the
  printed revision, container type and preservative, especially when an earlier label could have
  been reassigned. Each entered code must occur in the accepted plan and can be used once.
  As of 2026-12-07, the custodian can use the device camera on an empty
  container row. The browser reads one planned label at a time and checks that its code belongs
  to the accepted sample and is available for that row. The custodian can also type the code
  or use a keyboard scanner. Receiving the sample records each matched code with its assigned laboratory container label
  in staff submission history. A bottle can still be received without a code, including when an
  older declaration has none. Staff record unresolved differences in the receipt discrepancy.
- **Location.** As of 2026-12-06, a registered client sampler can request one device position
  for a sample on its collection form, including a prepared form used offline. The sampler can
  replace or remove it before recording collection. The named collection location remains required
  even when the sampler includes coordinates. Saving on the browser keeps the reading for recovery,
  printing and delivery. The field record preserves the latitude and longitude in WGS84 degrees,
  the accuracy radius in metres and the time the device acquired the position. A retry with a
  different reading leaves the first delivery intact. Shipment review, the draft field worksheet
  and the frozen custody sheet include the reading when the field collection matches the declared
  location, collection type and times. Intake staff can trace the original reading in shipment
  history. See the [W3C Geolocation specification](https://www.w3.org/TR/geolocation/#coordinates_interface)
  (consulted 2026-12-06). EPA's Latitude/Longitude Data Standard (2006) names collection method and
  datum as mandatory for data exchange; it does not bind laboratory field records, and exports
  that need it state the datum the device reports.
- **Sending the record to the client.** The portal makes the paper sheet available after
  submission and the field custody PDF available after a handover reaches the laboratory.
  The server saves each PDF at first download. A printable summary on a device can include
  unsent observations. Clients download the stored files in the portal. Email notices cover
  receipt only.

### Bottle kits and pickups with OpenBGA Lab Ops

Built (usable without Lab Ops):

- **Bottle types** (Catalog → Bottle types). Each has a unique code, name, container type,
  preservative, exact nominal volume and unit, optional notes, and the tests from the laboratory's
  own tests catalog it serves. Administrators maintain them and can retire or reactivate a type with
  a reason. Retired types keep their codes and history. Container and preservative suggestions come
  from receipt’s starter vocabularies and accept the laboratory’s own descriptions.
- **Kit templates** (Bottle kits → Kit templates). A template belongs to one project and lists
  bottle types, a quantity of each (1 to 50, a kit at most 200 bottles, the most labels one print
  job takes) and the tests each line is for. A bottle type appears once per template, a line needs
  at least one test, and a line can only use tests the bottle type serves. A project can have several
  templates with different names. Every change needs a reason and records the whole template before
  and after; the template keeps a revision number and a stale edit is refused.
- **Packed kits** (Bottle kits → Packed kits). Packing copies a template into a kit with its own
  number (`KIT-000012`), a snapshot of each line (bottle code, name, container, preservative,
  exact volume and unit, quantity, tests) and one planned bottle code per bottle
  (`KIT-000012-001`, unique, uppercase ASCII, at most 40 characters). The kit, its lines, its codes
  and its audit event are written in one transaction and never change or delete afterwards
  (PostgreSQL refuses it; a kit is sealed in the packing transaction, and a sealed kit takes no new
  lines or codes). Later changes to the template or the catalog do not touch a packed kit.
  Packing is refused, naming what is wrong, for an inactive template, project or client, a
  retired bottle type or an inactive test; the rows are locked and rechecked. The optional order
  number is a reference of up to 120 characters. Staff can explicitly check a supply order
  before packing when the optional connection is configured. Labels (4 × 2 in, Code 128) say PLANNED and "not a lab ID" and claim nothing about
  receipt, collection or preservation.
- **Who may act** (assumption, from the existing roles): staff read. Project managers (and admin,
  who holds the operational roles) define templates, because they prepare client work and manage
  projects. Custodians and project managers (and admin) pack kits, as they receive client
  samples. Bottle types stay with admin like the rest of the catalog. Client portal accounts have no
  access.
- **Kit codes.** A bottle code is the kit number and a three-digit sequence (`KIT-000012-001`):
  uppercase ASCII, at most 40 characters, unique across all kits. Where a client submission's
  planned labels carry generated `PLN-…` codes, a sample started from a kit carries the kit's
  codes, and every place that reads a planned code reads both: the labels, the Planned samples
  lookup and the camera, the offline lookup of prepared samples, carrier and direct handover and
  receipt matching. The grammar is strict: surrounding blanks and letter case are ignored, nothing
  else (`KIT-0000012` is not a kit).
- **Start a custody record from a kit** (Submissions → Start from a kit, also linked from Field
  work). A client user of the kit's client, including a registered sampler, enters a kit number
  or any bottle code of the kit and gets a new draft chain of custody for the kit's project. No
  general list of kits is shown to client users. Assumptions, chosen because a kit lists bottles and
  not sampling points, and so that the existing draft editor works unchanged:
  - Each line of the kit becomes one planned sample (a line with more than 20 bottles becomes
    several, the most a sample holds), named from the kit number and the line (`KIT-000012-L1`,
    `KIT-000012-L1A` when split). Its tests are the line's tests, its matrix is theirs, and its one
    container group has the line's exact volume and unit, container type and preservative as
    packed, with a quantity equal to the bottles. The kit's bottle codes, in kit order, are the
    sample's planned bottle codes. The client does not get a sampling plan: the collector,
    location and times start empty and are entered on each sample or when the collection is
    recorded. The kit number is the starting chain of custody reference, which the client can
    change.
  - The kit as packed is authoritative. Packing records, for each test, the analyte and method
    version rows as well as their names, unit and matrix, and the draft's matrix and tests come
    from that. A kit is usable only if every packed test still exists, is offered and is still the
    same: the same rows and the same names, unit and matrix. A renamed analyte, or another analyte
    given the old name and pointed at the same test, makes the kit unusable. A kit packed before
    the identifiers were recorded is usable only if its names still match and the audit trail shows
    no change to its test, analyte or method since it was packed; where that cannot be shown it is
    unusable. The container group keeps the full packed container type, never shortened. The
    packed volume and unit, bottle type, container type and preservative are carried whole in
    the submitted version (the "bottle" facts) and every display puts the volume and unit before
    the full type: the collection plan, the draft worksheet, the custody sheet, the submitted
    version and receipt. When packed bottle facts exist, the text is always built from them and
    never from the stored description. Only a label, which has a fixed size, shortens the type;
    it prints the volume and unit whole on a line of their own that wraps within the label (the
    label's text is a little smaller to make room).
  - The sample's containers and codes belong to the kit: the client can edit the other details and
    delete the sample (its bottles then are not on the shipment) but cannot change or reassign its
    containers. The draft's project stays the kit's project. Samples added by hand beside them
    get generated codes as usual.
  - A kit with a custody record can start another only after the draft was deleted (the existing
    rule: only a draft never submitted can be deleted). A submitted, returned, accepted or
    cancelled record keeps the kit, because bottles may already have been used. The link is saved
    with its audit event in the transaction that creates the draft, rechecked under the client,
    project, kit and catalog locks, and a second simultaneous start is refused. The kit page shows
    the record and its history ("Custody record started", "…deleted, kit free again"); the
    submission, for the client and staff, shows the kit; and at receipt a container group from a
    kit says so.
  - An unknown number or code, another client's kit and a kit that cannot be used (its project or
    client is inactive, a test or method of a line is retired, or a line's tests do not share
    one matrix) all give the same message to a client user, so nothing about other clients' kits
    can be learned. Only a client's own started kit says that its record already exists, naming it.
  - Not built: scanning with the camera on the start page, starting a record offline, merging
    two kits into one record.

With the optional supply connection, a custodian, project manager or administrator can
check an open order for the template client's exact account code. Open includes waiting for
the client or a third party. Packing rechecks the match and preserves the status, optional
ship date and tracking, check time and intended kit link with its audit history. The kit
uses only the template's bottles and tests. Staff can print labels even while the link is
pending and retry that same link from the kit. Manual packing never calls Lab Ops.
See [Operations](operations.md#lab-ops-supply-orders) for connection limits.

Kit stock, shipping and editing the order number after packing remain out of scope.

Lab Ops (checked 2026-12-01 at its default branch) records supply orders and one-time pickups as
ticket forms. A supply order lists catalog items by code, name, unit and quantity, with needed-by,
ship date and tracking; a pickup has ready time, container count, handling, site contact,
courier and picked-up time. Its catalog items carry no container, preservative or test as data.
The [inbound API](https://github.com/openbga/lab-ops/blob/aa6cd066f1eeaca2868533b42a16e47b024f8e11/docs/inbound-api.md#supply-orders-and-pickups)
(checked 2026-12-14) publishes account-scoped reads by ticket number, by the caller's own reference
or changed since a time. A separate scope permits posting links with an idempotency key. The
connection must have the matching client, site and category grants. The supply integration
uses a connection limited to supply-order categories. Pickup matching uses a separate
pickup-only connection because the response omits ticket category. Both are opt-in. Lab Ops owns the API definition.

- **Who holds what.** This product holds the bottle catalog, kit templates, packed kits, their
  labels and the custody record, because containers and preservatives follow method rules
  (Table II). Lab Ops holds order and pickup tickets; clients keep requesting kits and pickups there.
  Only identifiers, counts and times cross: ticket numbers, kit and custody record identifiers,
  client account code, site, ready time, container count, ship and pickup times, tracking, courier,
  item codes and quantities. No results, client sample IDs or analytes.
- **Direction.** OpenBGA Environmental LIMS reads from Lab Ops and writes links to it with a
  separate token per connection in deployment settings. It never opens or changes a Lab Ops ticket, and Lab Ops never
  calls OpenBGA Environmental LIMS. Clients match on the account code both products keep (unique when
  present in each); a missing or unmatched code refuses the step.
- **Steps.** Packing a kit against an order requires a supply order of the same client and records
  a link to the kit. As of 2026-12-15, a registered client sampler or intake staff can keep a
  typed pickup reference on a submitted or accepted shipment, or check and match one open
  pickup for the same client. If the list ends without a pickup, the configured link opens
  the Lab Ops request form. Confirming rechecks the ticket and sends a link to the submission.
  The shipment keeps the checked details, the account and time. The linked ticket can be
  checked again after it closes. Only staff see the courier. At receipt, staff can compare
  the site, ready time, container count, courier and pickup time. If there is no direct handover
  or carrier dispatch, the form suggests the courier for staff to check or change. The ticket
  never substitutes for a custody event. See [Operations](operations.md#lab-ops-pickups).
- **Alone or unreachable.** Without Lab Ops every kit and custody function works and order and
  pickup numbers are typed references. When Lab Ops is unreachable nothing waits on it: the last
  values read are shown with their time, and failed link calls are listed for staff to retry with
  the same idempotency key. The application has no background jobs, so retries are explicit.

### Equipment calibration and use checks

Compared 2026-12-01 with QM LIMS at its default branch. Built here: `laboratory.Equipment` and
`EquipmentEvent` (calibration and maintenance, stored certificate, external performer, correction
chain, laboratory-set next due date, retired status), a due-state queue, `Batch.equipment`, and
run calibration curves in `analytical` that QM LIMS does not have. Built 2026-12-10 (steps 1 and 2
of the roadmap card, ported from the QM LIMS design at its default branch): PostgreSQL refuses
updates and deletions on equipment events (`equipment_event_immutable`) and a use check on batch
equipment, off until an admin turns it on (`laboratory.EquipmentSetting`, a single row; absent
means off), with its evidence in `analytical.BatchEquipmentCheck` (also append-only,
`batch_equipment_check_immutable`). The check runs under the equipment row lock that recording
a calibration or a status change also takes. Built 2026-12-11 (steps 3 and 4): a passing calibration
counts for the use check only once someone else accepts it (`CalibrationAcceptance`, its own
append-only row; the use-check evidence names the acceptance), and a failed calibration takes the
equipment out of service at once and opens a `FailureReview` listing the batches that used it. Signed
acceptance is not adopted.

Assumptions of this build, for the owner to confirm:

- **Who accepts and decides.** The reviewer and admin roles accept calibrations and decide and close
  review items; analysts record. No new role. Acceptance is refused for the person who recorded the
  calibration and for the staff member named as having performed it (an outside provider cannot
  log in), and for the same people across the whole correction chain: nobody who recorded or
  performed any event a calibration corrects may accept the correction. One predicate serves the
  queue scope, the service (under lock) and PostgreSQL, which checks it at insert (refusing a chain whose parent is not there yet) and again at commit, when the whole chain exists.
- **What counts.** The latest uncorrected calibration among failures and accepted passing ones, by
  date performed, then order recorded. A newer passing calibration still awaiting acceptance does not
  displace an older accepted one; the use check says it awaits acceptance. The calibration due date,
  the equipment list, its Overdue filter, Lab overview and the dashboard queue read the same counted
  calibration as the gate; a pending calibration's date is shown separately.
- **Window of a review.** From the day of the last accepted passing calibration before the failure
  (a corrected calibration does not count; a calibration recorded before acceptance existed does) to
  the day of the failure, both days included, in laboratory days. With none earlier, from the start of
  the records. The batch list is fixed when the review opens. Review items are per assignment, not per batch: each certain and each uncertain
  assignment of equipment to a batch inside the window is its own item with its own decision, and a
  review cannot close until all are decided. Each assignment is a certain item in at most one
  review, attributed by the first rule that applies: (1) use-check evidence, by its equipment id;
  (2) an audit event that carries an equipment id, by that id (every one written from now on carries
  the id of the equipment row read under the lock); (3) an older event that carries only an asset ID
  and is the batch's latest assignment, by the batch's current equipment, ignoring the label; (4) any
  other label-only event whose asset ID has only ever belonged to one equipment, to that equipment;
  (5) any other label-only event whose asset ID more than one equipment has carried cannot be
  attributed, so it is listed in the review of each equipment that carried the ID as an item of its
  own kind (recorded under an asset ID more than one instrument has carried), needing a decision like
  any other and never presented as a certain attribution. A batch naming the equipment with neither
  evidence nor an assignment event is dated by its creation. A review reads the history and the
  batches' equipment while holding the equipment row, and every change of which equipment a batch
  names locks the equipment it leaves and the one it takes, so a reassignment in flight waits for the
  review and lands after it is sealed.
- **Decisions.** Two choices, results not affected or affected (follow-up needed), each with a reason;
  several may be recorded before closing and the latest stands; closing needs every item decided and
  ends decisions. Amending a report or repeating an analysis stays in the existing workflows.
- **Return to service.** Refused while any review is open, while the latest counted calibration is a
  failure, or while a failure has not been followed by an accepted passing calibration, judged on the failed
  calibration chains themselves, with or without a review (failures from before reviews existed are
  held to it, without creating a review): an accepted passing calibration must be later than the
  latest date any failed event in the chain carries, original or correction (an acceptance from before the failure never substitutes,
  and the use check agrees). Equipment that never
  failed returns as before. A status cannot be changed through the equipment edit.
- **Before acceptance existed.** Migration `laboratory.0003` gave each earlier passing calibration a
  legacy acceptance and an audit entry saying so; PostgreSQL refuses any new legacy acceptance, and
  reversing the migration is refused while any acceptance exists. Earlier failures get no review.
- **Concurrency.** A decision carries the latest decision of its batch as the form saw it and the
  closing carries the decisions of every batch; both are required and checked under lock.

- **Decision: port the design.** Extend the existing tables and services; copy code from QM LIMS
  with a note of its source commit (same AGPL-3.0-only licence and copyright notice, BGASoft Inc.
  and OpenBGA contributors). Existing
  rows, their audit events and the restore checks that name them (`verify_stored_files`,
  history-trigger inventories) stay valid. Open alternative: a shared package once both designs
  settle; today both products use the labels `laboratory`, `accounts` and `core`, so a package
  needs relabelled apps and new migrations in both. Not chosen: reading a QM LIMS deployment over
  an API, because a batch would reference a record outside this database and its restore checks,
  and a released result must not depend on another system being reachable.
- **Rules.** Equipment events are append-only in PostgreSQL. A use check, when the laboratory
  turns it on, refuses equipment that is out of service, retired, without any calibration, failed at
  its latest calibration or past its due date, and keeps the evidence with the batch; a calibration
  without a due date passes, with the missing date kept in the evidence. A passing calibration counts after
  acceptance by someone other than its recorder; a failed one takes effect at once. Calibrations
  recorded before acceptance existed count as accepted, with an audit entry saying so. A review
  after a failure lists batches that used the equipment between its last accepted passing
  calibration before the failure and the failure, with their result revisions and issued reports,
  taken from use evidence where checks are on and otherwise from `Batch.equipment` (one item per
  batch, so other equipment on a batch is not found), and needs a decision on each before
  the equipment returns to service. TNI 2016 EL-V1M2 5.5.5, 5.5.7 and 5.5.8 (clause numbers only,
  via the NY ELAP checklist) are the basis. PIN signatures are not adopted.

## Next: role dashboards

Added 2026-12-09 at the owner's request: a dashboard for each role, built from records the
product already keeps. The [roadmap](../website/about/roadmap/index.html#role-dashboards) lists
the eight increments in order. This section holds the rules and the definition of every figure.

What exists today: `/` (`core.views.dashboard`) opens a role page (`core/dashboards.py` registers
each page once: key and URL `/dashboard/<key>/`, who holds it, and its sections), the last one
chosen or the first the account holds. Bench, Receipt, Review, Release, Clients and projects and
Laboratory are built to this section, and so is the client portal home, with Laboratory
performance (`core/performance.py`, `/dashboard/performance/`) beside Laboratory. "Assigned to you" (nonconformances and training) and the time of calculation are on every
page, and a section that fails shows that it could not be calculated while the rest renders.
`tests/test_dashboard.py` proves every figure equals its list (the `figures_match_lists`
fixture) and bounds each page at 30 queries, not counting the two savepoint statements that
isolate each section. `laboratory:overview` (Lab overview) counts
expiring lots, equipment due, open nonconformances and training. The client portal home
(`reporting.portal_views.home`, built in `reporting.portal_home` on the same frame) is built to this
section. Registered field samplers start from Field work.

A figure that counts what a person may act on opens a list with that same filter: Review's
technical-review and external-result figures leave out the reviewer's own work and open Technical
review and Subcontracted tests with an `actionable` filter, while those lists, unfiltered, still
show everything. A figure that could not be evaluated because limits are not configured (QC
failures) is not counted as a failure and says so in a note.

Choices made building the Bench page (2026-12-10): "due today" is a delivery target on today's
date in the laboratory time zone, the delivery schedule's own reading, so a target earlier today
that has passed is in both the overdue and the due-today part. The worklist's Not in a batch view
leaves out rejected samples, so its count is the figure. "Open batches" are batches with status
Open, analytical and preparation each with its own list and its own figure. A QC failure is a
current measurement the batch's evaluator marks failed (`analytical.qc`), and "no corrective
action recorded for that target" means no action of any disposition under the key that binds a
disposition to the measurement and its limits; shortfalls and missing measurements are not
counted here.

Choices made building Receipt, Review and Release (2026-12-10): "Expected shipments" are accepted
submissions with planned samples not yet received (`Submission.pending_count`) and an expected
arrival today or earlier in the laboratory time zone; accepted submissions with planned samples
and no expected arrival are counted in words, not in the figure. Retention elapsed reads the sample
storage list's own definition (not disposed, no disposal hold, not on hold at receipt). On Review
the count is of batches, as the list shows batches: "Awaiting review and due today or overdue" is
the batches this reviewer may review with a submitted result whose order's target has passed or
falls today, and "held by QC or holding time" is a QC failure with no disposition or a submitted
result whose holding time was exceeded or could not be evaluated; the batch page also holds
approval for QC shortfalls and missing measurements, which need that batch's own evaluation and
are not read here. "Laboratory records" is the equipment figure and a link to Lab overview: the
expired-lots queue the page had before is on Lab overview and Laboratory, not on Review. On
Release, "ready" is a draft never issued with at least one test and every test approved or accepted
from an external source; a draft's delivery target is the earliest among the orders of its samples;
"approved awaiting a report" counts approved tests in no issued version, so tests in a draft report
are in it. A figure whose dates are missing (no delivery target, no expected arrival) says so in
words.

A figure about acting uses the gate of the service that performs the action, shared in one place:
what a reviewer may review is `analytical.independence` (not the person's own entry, submission or
calibration evidence, tested on the same current results for the batch count, the deadline parts
and the held part), `mdl_services.reviewable_study_ids` (the MDL review: not the calculator or an
input contributor, newest calculation, unchanged data), `receipt.subcontracts.reviewable_by` and
`laboratory.calibration.acceptable_by` (calibration acceptance, counted on Review as equipment, each
asset once, opening the equipment list's `due=accept` filter);
what a person may release is `reporting.queries.releasable_reports` (explicit release permission,
including a direct grant; not their own results or external entries; and every other check the
release service makes, which `reporting.content.gate_blocked_reports` runs over all candidate drafts
at once through `analytical.eligibility.reportable_results`: receipt dispositions, approval, QC
findings and shortfalls, holding time, preservation, calibration evidence, preparation, external
sources and the size limits). "Approved awaiting a report" reads history, not the current revision: a test
never linked to an issued version, on a sample that can be reported. The Release page is for staff
accounts (an account with a laboratory role) that hold the explicit release permission, by role
bundle or by a direct grant, as the release POST checks it; an account with no staff role is not
staff anywhere in the application and gets no dashboard page, with or without a grant; an account whose roles give it no page of its
own sees "Your work", its assigned records.

Choices made building Clients and projects and the portal home (2026-12-10): "My projects" are the
projects whose laboratory project manager (`Project.project_manager`) is the signed-in person; the
page opens on them when the person manages any, the switch to All projects is a request
parameter and is not remembered, and a project manager with no project sees all. The scope is a
list filter too (`manager=me`) on chains of custody, the delivery schedule, reports, quotes and
client submissions, so a figure and its list read the same projects. "Work due" counts the tests
the delivery schedule lists as outstanding work (not reported, not on a sample rejected at receipt)
and uses the schedule's own overdue, due-today and next-seven-days readings; the next seven days
run from now, so later today is in both. "Orders with no delivery target" counts orders, so it opens
chains of custody (the schedule lists tests): orders not cancelled with a sample received and no
target. The five most urgent orders are the first rows of chains of custody with work outstanding,
earliest target first and orders with no target last. "Reported orders without an invoice" treats
any invoice draft but a cancelled one (draft, issued, voided) as an invoice.
On-time delivery on this page is the Laboratory performance figure for the manager's scope
(`core.performance.delivery_records`, one definition of delivered, target in effect and on time, below), read
over the last 30 days and the 30 days before, counted back from the moment of reading (not
calendar months), as a comparison table with the period, the previous period and the change; it is
history, so it is outside the page's waiting total. "Reported orders without an invoice" takes its
delivered set from the same function. The portal's "Work in progress by
delivery date" counts samples (received, not yet reported, not held or rejected), because it opens
the samples list, with the part whose order's delivery date has passed and a table of the five
orders with the nearest dates, each row opening its own order's samples by the order's id (two orders can share a reference); samples whose
order has no date yet are said in words.

Choices made building Laboratory and Laboratory performance (2026-12-11): the Laboratory page
shows stages as one line of stations rather than a table, so every stage count is a figure that
opens its own list. "Tests overdue" and "due today" are two figures (the schedule's own `deadline`
values); a target earlier today that has passed is in both. Lots and standards have no figure on
Laboratory (they are not in the table above); the page links to Lab overview, which counts them.
Training counts every staff member's records, as the training list does for an administrator.
Certificates count by end date only (a certificate with no end date is never flagged); the note
counts those marked for printing that have expired. Last month's on-time figure is the count of
orders on time, opening the Orders list for that month, with its share in words.

Laboratory performance reads only stored times and recorded events:

- *Delivered.* A requested test is delivered when the first report version citing its result, or
  its accepted external result, is released. A test is requested when its sample was received or,
  for a test added to a received sample later, at the `sample.tests_changed` event that added it
  (its definition is in the event's `after` and not in its `before`). A matrix correction replaces
  a sample's tests rather than requesting new ones: each replacement takes the earliest request time
  among the tests it replaces, so work owed since receipt stays owed since receipt. An order is delivered at the
  first release time T at which every test requested at or before T on its non-rejected samples has
  been delivered at or before T, with at least one such test: going through the order's first
  release times in ascending order, the first that satisfies this. A test requested after T is new
  work, whether it was added to a received sample or comes with a sample received on the order later:
  it neither reopens nor moves the delivery, is not counted again in a later month, and is not part
  of the order's turnaround. A test requested before T that is not yet delivered holds the order
  open. Cancelled orders are left out. The month is the laboratory-time month of T (a delivery at
  00:00:00 on the first belongs to that month).
- *Target in effect.* The `order.rescheduled` events give it: the last change at or before delivery,
  else the target the first change replaced, else (never rescheduled) the order's target. A change
  after delivery does not count. "On time" is delivered at or before the target, so released
  exactly at the target is on time. Orders with no target are their own count and leave the share.
  The split by standard and rush reads the order's turnaround choice as it stands now; a change
  after delivery is recorded in `order.details_updated` but is not replayed.
  An order whose target was altered outside the recorded change (not possible in the application)
  would be read from its current value.
- *Turnaround.* The orders in the on-time figure (delivered, with a target): median and 90th
  percentile of the time from the order's earliest sample receipt (rejected samples included) to
  delivery, by linear interpolation between neighbouring values, in days to one decimal (half to
  even). The product document gives no percentile rule; this one is the project's choice.
- *Holding-time exceedances.* The first approved revision of each result in the month; evaluated
  means its stored holding status is met or exceeded, and the share is exceeded; no rule and not
  evaluable are their own count. A correction approved later is not counted again.
- *Batches needing reanalysis or rejected data.* Analytical batches closed in the month; a batch
  counts when, for at least one QC target, the latest recorded disposition is reanalysis required
  or reject affected data (a later acceptance of the same target clears it).
- *Results returned in review.* Approved and returned result revisions reviewed in the month; one
  result returned twice is two revisions.
- *Receipt exceptions.* Samples received in the month; hold, qualify, reject or a discrepancy as
  recorded by the `sample.received` event, not the sample's current disposition. A sample with no
  such event is shown as its own count and left out of the share.
- *Report amendments.* Report versions released in the month; the share that amend an earlier
  version, with the five latest reasons.

A historical figure reads the immutable record, never an editable one. What each reads: delivery
reads the citations frozen on released report versions (result revisions and accepted external
results), the order's recorded target changes, the recorded additions of requested tests and its
samples' receipt times; editing a report draft's sample scope, or adding a test after delivery,
cannot move a delivered month. Holding-time, returned-in-review and
first-approval figures read result revisions, which cannot change after review. Rework reads the
append-only QC dispositions and each batch's closing time. Receipt exceptions read the
`sample.received` event. Amendments read released versions. Three facts are read as they stand now
because the record keeps them only as current state: whether a sample is rejected (a sample
rejected, or restored, after delivery changes which tests an order needs), the order's turnaround
choice behind the standard and rush split (labelled "by current priority" on the page, and its links
filter on the same basis), and, for an order never rescheduled, its target. A withdrawn test leaves
no record and was never delivered, so it is out of scope at every time: as the project's choice, an
order whose last outstanding test is withdrawn counts as delivered at its last release, in that
month.

Every number opens the records behind it for that month: Orders (`delivered`, `delivery`), Samples
(`received_month`, `at_receipt`), Batches & QC (`closed`, `rework`), Reviewed results
(`/analytical/review/history/`, a list of approved and returned revisions) and Issued report
versions (`/reports/versions/`). The page computes all twelve months in a fixed number of queries.
Not computed: a working calendar, targets set by the product, proficiency testing, and the
delivery target as the client first agreed it where an order was created without an
`order.created` target (the first recorded change gives it).

### Rules for every dashboard

- **One page per role.** Roles are the groups in `accounts.roles.ROLES`; release authority is the
  `authorize_release` permission. Pages: Bench (`analyst`), Receipt (`custodian`), Review
  (`reviewer`), Release (any account that can authorize release), Clients and projects
  (`project_manager`), Laboratory (`admin`), with Laboratory performance as a report page beside
  Laboratory. Client users have the portal home. A person with several roles sees links to each
  of their pages at the top of `/`; each page has its own URL, and the last page chosen is kept
  as a server-side preference for the account (`core.preferences`). Without a preference, the
  first page in the order above that the account holds opens. Admin's implied operational roles
  give it every page, but Laboratory opens first.
- **Order on the page.** Work first (queues the role acts on), then risk (what is about to go
  wrong), then performance, which only Clients and projects and Laboratory performance have.
  At most seven items per page as rendered; a line of related queues counts as one item, and
  every panel the page renders for itself is an item: each section, each table panel a section
  renders on its own (the nearest holding deadlines) and the "Assigned to you" line every staff
  page carries, so a page declares at most six sections and table panels (checked when the page
  is registered). Announcements stay above the queues as today. "Recently received" moves to
  Receipt only.
- **A queue is a link to a list.** Every figure opens an existing list with the filter that
  produces it, and the list's count equals the figure at the moment of reading. Where a list
  lacks the filter, the increment adds it to that list (and to its page help) rather than
  building a second list. The dashboard never shows rows the list cannot show. A list of "the
  five nearest" shows the first five rows of the linked list in its linked order.
- **Counts, overdue parts and oldest.** A queue shows its count, the part that is overdue or due
  today where the work has a due time, and the age of its oldest item. "Due today" means a
  delivery target (`Order.due_at`) before the end of the current day in the laboratory time zone
  (`TIME_ZONE`); "overdue" means a target already passed. Holding-time warnings use each rule's
  own warning window, which the laboratory sets; the product adds no default.
- **Authorization.** A figure counts only records the person may open, through the same
  server-side scope as the linked list. Staff pages are refused to client users, and portal
  figures count only the signed-in client's records. Dashboards show sample, order, batch and
  report identifiers, never personal data beyond the staff names the linked lists already show.
  No figure ranks or compares individual staff. Figures count samples, tests, batches, orders and
  reports, never people, so a small count identifies no one; the portal shows a client only its own
  records.
- **Stored facts.** Figures come from stored timestamps and recorded events: receipt time,
  delivery targets and their audited reschedules (`order.rescheduled`), result revision
  submission and review times, holding status stored on each result revision when it was
  entered, QC corrective actions, report version release times and the `sample.received` audit
  event. A figure never infers history from a record's current state when the event exists.
- **States.** A queue with nothing waiting shows a muted 0 and the page says "Nothing is waiting
  for you right now" when every queue is empty, as today. A section the account may not open is
  absent. A figure whose inputs the laboratory has not configured says so in words (for example
  "No holding-time rules apply to these tests", "12 orders have no delivery target") rather than
  showing 0. If one section's query fails, that section shows that it could not be calculated and
  the rest of the page still renders. Every page shows the time its figures were calculated.
- **Presentation.** Queues use the existing line diagram (`docs/ui-standards.md`): label as the
  link, status pill with words, count, oldest item. Lists of five are tables. Performance figures
  are a table with the current period, the previous period and the change, each with its
  numerator and denominator; a trend is a Chart.js line with the same table as its text
  alternative. Status never by colour alone; both themes, phone and desktop, keyboard.
- **Cost.** Work and risk figures are calculated on request, one aggregate query per queue where
  possible. Each role page has a query-count test with a stated bound (at most 30 queries for a
  role page, 40 for Laboratory performance) on the seeded demonstration data. Nothing is stored
  or cached between requests in these increments.
- **Page help and demonstration.** Each page gets help under `docs/pages/` that defines every
  figure in the words below. `seed_demo --full` leaves at least one item in every queue and enough
  history for each performance figure to show a current and a previous period.
- **Done means.** On the public demonstration, each demo account (`demo_analyst`,
  `demo_custodian`, `demo_reviewer`, `demo_approver`, `demo_project_manager`, `demo_client`, and
  `demo_admin` for Laboratory and Laboratory performance) lands on its page; every section shows
  at least one item; following any figure opens a list with the same count; the page help
  defines each figure; and the page reads correctly in both themes and at phone width. Tests
  cover role scoping, count-equals-list for every figure, client isolation on the portal, the
  per-section error state and the query bound.
- **Leaves out, for every dashboard.** A dashboard builder, per-person arrangement of tiles,
  real-time push, export to business-intelligence tools, comparison between laboratories,
  forecasts, targets the product sets and email digests.

### Bench (`analyst`)

Decisions: what to pick up next, what will miss its holding time, what came back for correction.
Shared queues: every analyst sees the same work, as the worklist does today.

| Figure | Definition | Opens |
| --- | --- | --- |
| Tests not yet in a batch | Requested tests whose result is awaiting entry and in no batch, excluding rejected samples. Overdue and due-today parts by the order's delivery target; oldest by sample receipt | Worklist, `status=not_batched` (add a `deadline` filter with the delivery schedule's values) |
| In a batch, awaiting entry | Result awaiting entry and assigned to a batch | Worklist, `status=awaiting` |
| Entered, not submitted | Current revision entered and not submitted | Worklist, `status=draft` |
| Returned for correction | As built: current revision returned, oldest return first | Worklist, `status=returned` |
| Holding time at risk or expired | As built, plus the five tests with the nearest holding deadline (lab ID, method, analyte, matrix, time left or time past) and the expired part | Worklist, `holding=at_risk`, sorted by holding deadline |
| Open batches with a QC failure awaiting a disposition | Open analytical or preparation batches with a current QC measurement that evaluates as failing against the configured limits and no corrective action recorded for that target. Oldest by batch creation | Batch list (add the filter) |
| Equipment and materials | As built: equipment calibration or maintenance overdue; lots expired and still on hand | Equipment list `due=overdue`; lot list `state=expired` |

This increment also builds the frame used by the other pages: page selection and preference,
the shared queue and section declaration, the count-equals-list test for every figure, the
freshness time, the per-section error state and the query-count test. The queues "Nonconformances
assigned to me" and "My training records expired or expiring within 30 days" stay on every staff
page as a short "Assigned to you" line.

### Receipt (`custodian`)

Decisions: what arrives today and what to receive first, which samples need a disposition, which
short holding times have started.

| Figure | Definition | Opens |
| --- | --- | --- |
| Client submissions to accept | As built; oldest by submission time | Submissions, `status=submitted` |
| Expected shipments | Accepted submissions with planned samples not yet received and an expected arrival today or earlier; late part when the expected arrival is before today; oldest by expected arrival | Submissions (add the filter) |
| Samples on hold at receipt | As built; oldest by receipt time | Samples, `disposition=hold` |
| Holding time at risk or expired, not yet in a batch | The Bench figure limited to tests not in a batch, with the five nearest | Worklist, `status=not_batched&holding=at_risk` |
| Retention elapsed, awaiting disposal | Stored samples whose retention date has passed and that have no disposal hold | Sample storage, `state=elapsed` |
| Recently received | As built: the ten newest received samples | Samples |

### Review (`reviewer`)

Decisions: which batch to review next, what is blocked by QC or holding time, which results are
due to the client soon, which calibrations to accept.

| Figure | Definition | Opens |
| --- | --- | --- |
| Batches awaiting technical review | As built, including the note for batches holding only the reviewer's own results; oldest by submission; part held by QC or holding time | Review list; held part with `state=held` |
| External source results awaiting review | As built, excluding the reviewer's own entries | Subcontracts, `state=unreviewed` |
| QC failures awaiting a disposition | The Bench figure: reviewers also record dispositions, including for preparation QC | Batch list (same filter) |
| MDL calculations awaiting review | Latest calculation recorded and not reviewed | MDL studies, `state=pending_review` |
| Awaiting review and due today or overdue | Submitted result revisions whose order is overdue or due today | Review list (add a `deadline` filter) |
| MDL studies past 13 months | Latest calculation older than 13 months (40 CFR 136 Appendix B, as already cited) | MDL studies, `due=overdue` |
| Laboratory records | Equipment calibration or maintenance overdue, and a link to Lab overview for lots, nonconformances and training | Equipment list `due=overdue`; Lab overview |
| Equipment awaiting your calibration acceptance | Equipment with a passing, unaccepted calibration that the reviewer may accept, each asset once: not one the reviewer recorded or performed, not in a correction chain the reviewer is part of, not on a retired asset (the Accept action's independence rule) | Equipment list, `due=accept` |

### Release (release authority)

Decisions: which report to release next, which issued report needs an amendment, what is due
to a client today.

| Figure | Definition | Opens |
| --- | --- | --- |
| Draft reports ready to release | Draft reports never issued whose tests are all approved or accepted from an external source. Overdue and due-today parts by the earliest delivery target among the report's orders; a note counts those for clients with an account-hold notice | Reports (add `attention=ready`) |
| Issued reports with changed results | As built | Reports, `attention=changed` |
| Draft reports with unapproved tests | As built | Reports, `attention=unapproved` |
| Approved, awaiting a report | Requested tests approved and not in any issued report version; overdue and due-today parts; oldest by approval | Delivery schedule, `stage=approved` |

### Clients and projects (`project_manager`)

Decisions: which client deliveries are late or at risk, what commercial paperwork waits, which
clients need a call. The page opens scoped to "My projects" (`Project.project_manager` is the
signed-in person) when they manage any project, and offers "All projects". The scope is a list
filter too: the increment adds a project-manager filter to the delivery schedule, reports,
quotes, submissions and orders where they lack one.

| Figure | Definition | Opens |
| --- | --- | --- |
| Client submissions awaiting a decision | Every Submitted submission with a version to review, in scope: the laboratory accepts it or returns it, both are decisions. The part *on an inactive project or client* counts those Accept would refuse until the project or client is active again (Return still works); a note says so, and they stay in the Submitted list | Submissions, `status=submitted`; the part adds `inactive=yes` |
| Draft quotes | As built, in scope | Quotes, `status=draft` |
| Reports to finish | Draft reports, and issued reports with changed results, in scope | Reports, `status=draft`; `attention=changed` |
| Reported orders without an invoice | The billing backlog: orders, not cancelled, that are delivered (the shared definition below) and have no invoice draft other than a cancelled one. The part *cannot be invoiced yet* counts those for which the draft invoice action would refuse a draft whatever source is chosen, by that action's own planning (`commercial.invoices.plan_draft`): received tests (at most one draft's lines), an active price list that prices every test or an accepted quote that matches them with their quantities, one line for every requested test, and amounts and total in range | Chains of custody, `billing=uninvoiced`; `billing=unbillable` |
| Work due | Requested tests not yet reported on non-rejected samples, overdue, due today and due within seven days, plus the five orders closest to or furthest past their target (chain of custody, client, target, tests outstanding) | Delivery schedule, `deadline=overdue`, `today`, `week`; the five orders: Chains of custody, `work=outstanding`, sorted by target |
| Holding time at risk or expired | The Bench figure, every test in the laboratory (the Worklist has no project manager scope); the page keeps it because a project manager's menu has no Bench or Worklist | Worklist, `holding=at_risk` |
| No delivery target | Orders in scope with received samples and no delivery target; they cannot be counted as on time | Chains of custody, `deadline=unscheduled` (the schedule lists tests, this counts orders) |
| On-time delivery | The Laboratory performance figure for the scope (`core.performance.delivery_records`), last 30 days against the 30 days before, as a comparison table (period, previous period, change): the share on time with its numerator and denominator, delivered late, delivered with no target, all delivered. History, outside the waiting total | Chains of custody, `delivered=last30` or `prior30` with `delivery=on_time`, `with_target`, `late`, `no_target` or none |

### Client portal home (client users)

Decisions: what the laboratory needs from the client, when results will arrive, what is new.

| Figure | Definition | Opens |
| --- | --- | --- |
| Submissions returned for changes | The client's submissions with status returned | Portal submissions, `status=returned` |
| Draft submissions | Not yet sent; oldest by creation | Portal submissions, `status=draft` |
| Samples on hold or rejected | As built, as counts with the five newest | Portal samples, `status=on_hold`; `status=rejected`; the five: `status=attention` |
| Work in progress by delivery date | The client's samples received and not yet reported (held and rejected excluded): count, the part whose order's delivery date has passed, and the five orders with the nearest dates (chain of custody, project, samples, date) | Portal samples, `status=open`, `deadline=overdue`; a row: `order=<order id>`, which must be one of the client's own orders |
| Latest reports | As built; amended versions marked | Portal reports |
| Amended in the last 30 days | Reports whose newest version is an amendment released in the last 30 days | Portal reports, `amended=recent` |

The portal shows a delivery target only as the date agreed with the laboratory, never a promise
computed by the product. Leaves out results above a limit: the location comparison takes a limit
for each request and stores none, so a home figure would need stored client limits first.

### Laboratory (`admin`)

Decisions: where work is piling up, what will miss its delivery target or holding time, which
quality records are falling behind.

| Figure | Definition | Opens |
| --- | --- | --- |
| Work in house by stage | One station per delivery-schedule stage (not batched, awaiting entry, entered, returned, awaiting review, approved awaiting report, and the external stages): tests, overdue part, oldest by receipt. Tests already reported and tests on samples rejected at receipt are not in the house | Delivery schedule, `stage=<stage>` (a stage filter leaves out rejected samples unless a disposition is chosen) |
| Tests overdue or due today | Not reported, non-rejected | Delivery schedule, `deadline=overdue`; `today` |
| Holding time at risk or expired | The Bench figure | Worklist, `holding=at_risk` |
| Samples on hold at receipt | As on Receipt | Samples, `disposition=hold` |
| Quality records | Nonconformances overdue; equipment overdue; MDL studies past 13 months; staff training expired or expiring within 30 days | NC list `overdue=yes`; equipment `due=overdue`; MDL `due=overdue`; training `state=attention` |
| Laboratory certificates | Certificates in the laboratory profile expired or ending within 60 days (the end date itself is included); new reports leave an expired certificate marked for printing off | Laboratory profile, `state=attention` |
| Performance | Last month's orders delivered on time, with the late and no-target parts, and a link to Laboratory performance | Orders, `delivered=<month>&delivery=on_time` |

### Laboratory performance (`admin`)

A report page, not a queue page. It answers how the laboratory is doing for a management review
or a monthly meeting. Period: a calendar month in the laboratory time zone, last complete month
by default, compared with the month before, with a twelve-month trend table and line. Calendar
time throughout: a working calendar is part of the Later management view. Every figure shows
its numerator and denominator and opens the records behind the numerator.

| Figure | Definition |
| --- | --- |
| On-time delivery | Of the orders delivered in the period that had a delivery target, the share delivered by it. A requested test is delivered when the first report version citing its result (or its accepted external result) is released. An order is delivered when every requested test on its non-rejected samples is delivered; its delivery time is the latest of those. The target is the one in effect at delivery, taken from the order's reschedule events; a change after delivery does not count. Excludes cancelled orders. Orders delivered without a target are shown as their own count. Split by standard and rush |
| Turnaround | For the same orders, the median and the 90th percentile of the time from the first sample receipt on the order to delivery, in days to one decimal |
| Holding-time exceedances | Of the results first approved in the period whose approved revision was evaluated against a holding rule, the share stored as exceeded; by method. Results with no rule or not evaluable are shown as their own count |
| Batches needing reanalysis or rejected data | Of the analytical batches closed in the period, the share with at least one QC corrective action whose latest disposition is reanalysis required or reject affected data; by method |
| Results returned in review | Of the result revisions reviewed in the period (approved or returned), the share returned; by method |
| Receipt exceptions | Of the samples received in the period, the share whose disposition at receipt (from the `sample.received` audit event) was hold, qualify or reject, or that had a discrepancy recorded at receipt; split by disposition |
| Report amendments | Of the report versions released in the period, the share that amend an earlier version, with the five latest amendment reasons |

Basis: management review inputs include the outcome of QC and proficiency testing, corrective
actions, complaints, client feedback and changes in the volume and type of work (TNI 2016
EL-V1M2 4.15.1, clause numbers via the NY ELAP checklist; ISO/IEC 17025:2017 8.9.2), and QC data
are recorded so that trends can be seen (TNI 2016 EL-V1M2 5.9.1; ISO/IEC 17025:2017 7.7.1).
Sample acceptance covers adherence to holding times (EL-V1M2 5.8.6). These say what a
laboratory reviews; the definitions above and the choice of figures are the project's own, and
no figure states that the laboratory meets a requirement. Proficiency-testing figures wait for
proficiency-testing records (Later, quality system records).

## Next: receipt and bench evidence

These increments use existing records and can be verified with synthetic samples and files. The
photo of damage at receipt and the percent solids source are built (2026-12-14). The client
receipt copy is built (2026-12-14) and described with portal submissions above.

| Increment | Scope and rules |
|---|---|
| [Photograph damage at laboratory receipt](../website/about/roadmap/index.html#receipt-photos) | Built 2026-12-14. A custodian may attach one original image when receiving a sample: a new sample, a sample added to a chain of custody, or an expected sample from an accepted portal submission, including a direct handover. The file must be a still JPEG or PNG of at most 10 MiB and 16 million pixels, checked from its content. It is saved unchanged with its SHA-256 and the receipt custody event in the same transaction as the attributed receipt, and the database refuses to change or delete it. Staff with access to the sample can retrieve it from receipt history. It stays with the original inspection through any correction, and the history lists a sampler’s handover photo separately as the sampler’s. The receipt decision still follows the existing rules. Staff images stay in the laboratory workspace; client accounts cannot open them. Stored-file verification and upgrade notes count them as Receipt photos. Adding a photo after receipt is not available. |
| [Use a recorded percent solids result](../website/about/roadmap/index.html#percent-solids-source) | An analyst explicitly selects a current, approved, unqualified numeric percent solids worksheet result for the same soil sample. Save the exact percentage consumed by the calculation and the source revision with the new result revision. Validate eligibility at save, including the worksheet kind, unit and the existing permitted range for the correction. Review shows the source weighings and flags a later source correction. Saved values and issued reports keep their original inputs. Manual entry with its source stays available. Built: `analytical/solids_sources.py` holds the eligibility rule and the save-time checks; the cited revision is `ResultRevision.solids_source`, its exact reported text becomes the percent solids, and the flag is read when a page is shown, never stored. A correction of the source does not hold related results (owner follow-up; default: flag it to the reviewer and use the existing review and amendment process). |

Sources checked 2026-12-14. The US EPA's [ERLN Laboratory Requirements Document v1.6](https://nepis.epa.gov/Exe/ZyPURL.cgi?Dockey=P100ZP8I.TXT)
§4.4 describes recording condition, reconciling the shipment and returning a custody copy in
that program. An [EPA program procedure](https://nepis.epa.gov/Exe/ZyPURL.cgi?Dockey=P100WICF.TXT)
for antimicrobial products (§12.1(f)) illustrates using photos to document condition at receipt.
[SW-846 Method 6010D](https://www.epa.gov/sites/default/files/2015-12/documents/6010d.pdf)
§§11.5 and 12.2 describe the separate determination used in the existing dry-weight worksheet.
The client receipt copy’s fields (built 2026-12-14, described with portal submissions above), the
optional staff photo at receipt, and the worksheet’s choice and freezing of a source result are
product decisions.

## Next: temperature and QC limit records

Each increment extends existing equipment, receipt or QC records and can be verified with
synthetic records. The thermometer correction at receipt is built (2026-12-15) and updating QC
limits from a control chart is built (2026-12-14); refrigerator temperatures are planned.

| Increment | Scope and rules |
|---|---|
| [Apply a thermometer’s correction at receipt](../website/about/roadmap/index.html#thermometer-correction) | Built 2026-12-15. A calibration event for a thermometer may carry one exact correction in °C. At receipt the custodian may choose an in-service thermometer from the equipment register. The receipt keeps the reading exactly as typed, the thermometer, the correction taken from the calibration that counts for the equipment check (a newer calibration awaiting acceptance does not replace it), and the corrected temperature (reading plus correction). The preservation screen evaluates the unrounded corrected value and shows both. Without a registered thermometer, or when the calibration that counts is a failure or has no correction, the screen uses the reading as today and says that no correction was applied. New report versions print the reading, the correction and the corrected temperature; issued versions are unchanged. A receipt correction keeps the original reading, thermometer and correction. Earlier receipts are not recalculated. Built: the correction is `EquipmentEvent.temperature_correction` (°C, at most three decimal places, a thermometer’s calibration only; a thermometer is equipment whose type contains the word thermometer); `laboratory.calibration.thermometer_correction` picks the calibration that counts; `receipt/temperature.py` applies it on every receive path and keeps the thermometer, calibration, correction and corrected value on the sample, and PostgreSQL refuses a corrected value other than reading plus correction. Only in-service register thermometers are offered at receipt. A receipt correction that changes the thermometer takes the correction that counts for the new one at that moment; one that keeps it keeps the correction on the receipt (planner’s default, owner to confirm). The client receipt copy keeps its fields and shows the temperature as read (default, owner to confirm). The preservation evidence gains the correction only when one applied, so assessments of earlier receipts stay current. |
| [Record sample refrigerator temperatures](../website/about/roadmap/index.html#storage-temperatures) | Reviewers and administrators, who manage the equipment register, set an inclusive acceptable range in °C on equipment used to store samples. Custodians and analysts record a reading with its time and thermometer. The reading is kept exactly as typed; a registered thermometer’s correction applies as at receipt. A reading outside the range is flagged on the equipment record and counted on the Laboratory dashboard, which also shows when each unit was last read. Readings are never edited: a correction adds a record with a reason. Staff only. |
| [Update QC limits from a control chart](../website/about/roadmap/index.html#qc-limit-updates) | Built 2026-12-14. From a control chart an administrator selects points and sees their count, mean, sample standard deviation and mean ± 3s, with and without points marked as suspect, beside the limits in force. Adoption saves new bounds, a reason, an effective time no earlier than the adoption and the selected points as a new limit version; the adopted bounds may differ from the calculation, and the product does not check them against the method’s. Adoption needs a limit in force and at least two selected points; fewer than 20 points is shown, not refused. It is refused when the limits in force changed after the page showed them. A QC measurement is judged against the version in force at its analysis start (the highest-numbered version whose effective time is at or before it), on the batch page, in review, approval and release, on charts and dashboards and in the QC summary of new report versions, and each evaluation names the version. An adopted version therefore changes nothing for QC analyzed before it takes effect, creates no hold on approved results, and a later adoption replaces a waiting one from its own effective time. Existing limits, and limits added on the configuration form or by the CSV setup import, are version 1, in force from the start. Changes on the form or by import change the version in force now and keep the earlier rule: every current QC measurement that version covers, on open or closed batches, is evaluated again, and a failure holds release of approved results until a reviewer records a corrective action or the QC is corrected. While an adopted version waits for a future effective time, the form and the import change the version in force until then, and the waiting version takes effect as adopted. A version that is no longer in force cannot be changed, so a wrong bound is corrected before adopting. The adoption record cannot be changed or deleted. The limit history lists every version with who adopted it, when, why, its effective time and the points behind it. Approved results and issued reports are unchanged. |

Sources checked 2026-12-14. EPA’s drinking water certification manual
([EPA 815-R-05-004](https://nepis.epa.gov/Exe/ZyPDF.cgi?Dockey=30006MXP.txt), fifth edition,
January 2005) Chapter IV, 7.1.5, keeps each thermometer’s calibration date and correction factor
and checks infrared thermometers daily; Chapter V, 3.9.2, records the calibrated-corrected
temperature of the microbiology laboratory’s refrigerator on each day it is in use and the
laboratory is staffed; Chapter IV, 7.2.8, charts laboratory fortified blank recoveries and sets
control limits at the mean ± 3S of 20 to 30 results, recalculated after every five to ten new
results, which should not exceed the method’s. The US EPA’s
[ERLN Laboratory Requirements Document v1.6](https://nepis.epa.gov/Exe/ZyPURL.cgi?Dockey=P100ZP8I.TXT)
§4.4.11 records where samples are stored and §4.10.4 lists storage temperature records.
[40 CFR 136.3](https://www.ecfr.gov/current/title-40/part-136/section-136.3) Table II footnote 18
sets ≤6 °C for aqueous samples, and [40 CFR 136.7](https://www.ecfr.gov/current/title-40/part-136/section-136.7)(c)(1)(viii)
lists control charts among the QC elements of a laboratory’s procedure when a Part 136 method has
no QC of its own. [SW-846 Method 8000D](https://www.epa.gov/sites/default/files/2015-12/documents/8000d.pdf)
Rev. 5 (March 2018) §§9.6.1–9.6.5 and 9.6.10 describe in-house limits as the mean ± 3s of at
least 20 results, regular updates, and evaluation against the limits in place at analysis; it
is guidance for chromatographic methods. The ERLN document is a program requirement and the
manual and 8000D are guidance; none is a rule for every commercial laboratory. Adding the
correction to the reading, one correction per calibration, who records and adopts, and the
effective time on limits are product decisions.

## Next: client access and project requirements

These increments are planned. Each extends existing portal, invoice, account or result records
and can be verified with synthetic records.

| Increment | Scope and rules |
|---|---|
| [Download issued invoices in the portal](../website/about/roadmap/index.html#portal-invoices) | Every active portal account of a client can list that client’s issued and voided invoices (number, order, issue date, due date if any, total, status) and download the PDF stored at issue, byte for byte. Drafts and cancelled drafts never appear. Edit and void reasons and tax assessment references stay internal. Another client’s invoice is refused like any other client’s record. No email, payment, balance, statement or credit note. The demo seed issues one synthetic invoice for the demo client. |
| [Invite a client contact to the portal](../website/about/roadmap/index.html#portal-invitations) | From the client page, an administrator (the `admin` role; today only a superuser can create a portal account) enters a name and email; the application creates a portal account for that client that cannot sign in, and emails a single-use link, valid for seven days, to set a password. Until the link is used, password sign-in, password reset and emailed sign-in codes give no access to the account; using the link activates it. A used, expired, cancelled or unknown link gets the same refusal, which reveals nothing about the account. An address that already belongs to any account is refused, and an invitation never changes an existing account. The client page shows Invited, Active or Inactive and who invited. A new link cancels the earlier one; deactivation stops sign-in and keeps the account. Each step is recorded in the client’s history with its actor. Project managers and client users cannot invite. The invitation is an account email, like a password reset, sent to the address entered whether or not client notices are turned on. Without a configured email service the action is unavailable. Staff accounts stay in the administration site. |
| [Flag a result above a project’s required reporting limit](../website/about/roadmap/index.html#required-reporting-limits) | Project managers record on a project, with a reason, a required reporting limit for an analyte, matrix, unit and reporting basis (wet or dry weight for soil), and its source as text. The result page, technical review and release readiness mark a result whose applied reporting limit exceeds the requirement, compared exactly as decimals; a result whose unit text or reporting basis differs is listed as not compared. A project’s requirements are listed with their earlier values and reasons; a project has no record page today, so the increment adds the place where they are read. The flag is read when a page is shown, never stored, and blocks nothing. Clients, report snapshots and issued reports do not show it. |

Sources checked 2026-12-15. [40 CFR 122.44](https://www.ecfr.gov/current/title-40/part-122/section-122.44)(i)(1)(iv)
(eCFR, current text, last amended 2023-11-27) has NPDES permit monitoring use sufficiently
sensitive approved methods: the method minimum level is at or below the permit’s effluent limit,
or it is the lowest among approved methods. Comparing the laboratory’s applied reporting limit
with a recorded project requirement is a product decision and does not decide method
sensitivity. Portal invoice copies follow the published practice of some commercial laboratories;
which portal accounts see invoices, the invitation link and its seven-day validity, who invites,
and sending the invitation as an account email rather than a client notice (decision 12 is
unchanged) are product decisions.

## Quality bar for implementers

The project wants clean, reusable code, standard libraries and components, a professional interface, and no overengineering. For this domain that means:

- Prefer a few well-modeled concepts (sample, container, test, batch, result, report version) over configurable generality. Add configuration only where a lab must change it: methods, analytes, units, limits, holding rules, qualifiers.
- Professional means dense, scannable, keyboard-friendly tables for receipt, batches and review, with clear status, holding-time warnings and queues per role. Chemists work in volume.
- Staff navigation shows work destinations for the account’s effective roles and explicit capabilities, combines destinations across roles, and omits empty sections. Related record links and direct pages retain their existing authorization; client portal navigation remains separate.
- Tests concentrate on the rules in the table above: holding-time computation, QC evaluation, separation of duties, report immutability and amendment lineage, audit completeness. Skip tests that restate framework behavior.
- Keep documentation to intent and constraints. Do not duplicate the code in prose.
- Every application page has contextual operator documentation, opened by a top-right icon
  in a resizable right panel. It follows page and form navigation and remembers its open/closed
  state and preferred width in the current browser for the current account. Document purpose,
  every action, tab and field (including its use and record relationships), and implicit filters,
  eligibility and other page rules. Keep this help current in the same change as the behavior.
  Operator help describes the user's workflow; source remains the implementation reference.
- Use only synthetic data. No real client, site or permit identifiers anywhere in the repository, demo or tests.

## Project decisions

| # | Decision | Status | Effect |
|---|---|---|---|
| 1 | Lab type: commercial water, wastewater and soil lab | Confirmed | Sets the product's audience. The owner removed the US-only market scope on 2026-12-13 |
| 2 | Tenancy: one lab organization per deployment | Confirmed | No multi-lab isolation layer. Clients are records inside the lab |
| 3 | First-release focus: chemistry first, with drinking water compliance, microbiology and other disciplines deferred | Working default, not an exclusion | Contributors may widen scope when it is cheap and does not distort the core. Microbiology (counts, most probable number) and drinking water program reporting would change the result model |
| 4 | Client access: read-only client view in milestone 1, client-submitted COC in milestone 2 | Working default | Revisit only if client-entered orders are wanted in the first release |
| 5 | First electronic deliverable: PDF in milestone 1, one exploratory EDD in milestone 2 | Working default | Choosing a real recipient early pulls batch, QC and qualifier detail into the first data model |
| 6 | Accreditation posture: support the records NELAP and ISO/IEC 17025 labs need, no compliance claim, state rules added on request | Working default | State and accreditor change report content, retention and scope marking |
| 7 | Review independence: nobody approves a result they entered or submitted. Recording a batch's QC measurements does not by itself bar that person from approving the batch's sample results; only accepting a QC failure is refused to whoever measured it | Working default | Whether QC measurements count as a reviewer's own work is laboratory policy. Decide before real use; a stricter rule changes who can review |
| 8 | Field chain of custody: installable web app served by this application; offline period 7 days; staff field samplers and client users; clock offset limit 5 minutes; drawn signature only for a person without an account; field readings never reported as results | Working default, owner to confirm | Sets who carries laboratory data offline and for how long, and what a custody signature means |
| 9 | Lab Ops link: clients matched by account code; client samplers may match a pickup from the field app; Environmental LIMS only reads Lab Ops tickets and writes links; Lab Ops address and token are deployment settings | Working default; the API is Lab Ops' to define | Opening pickups from the field app would need Lab Ops to accept new pickups through its API |
| 10 | Equipment checks: port the QM LIMS design into the existing tables rather than share a package or read over an API; earlier calibrations count as accepted; use checks off until turned on; a calibration without a due date passes the use check | Working default; shared package stays open | A shared package later would relabel apps and add migrations in both products |
| 11 | Role dashboards: one page per role; the last page chosen opens next, otherwise the first held in the order Bench, Receipt, Review, Release, Clients and projects, Laboratory, with Laboratory first for `admin`; project managers start on their own projects; Laboratory performance for `admin` only, by calendar month in calendar time; certificates flagged 60 days ahead; no stored figures | Working default, owner to confirm | Whether a reviewer or another role also reads Laboratory performance is laboratory policy; a working calendar changes turnaround (Later, management view) |
| 12 | Client email notices: off until the admin role turns each kind on; recipients are the client's active portal users who have not opted out; no typed address and no staff are mailed; no result in any message | Working default, owner to confirm | Mailing a contact's typed address, notifying staff or adding a digest needs an owner decision on whose addresses and consent count |

## Evidence and limits

- Federal rules cited are in the eCFR, queried 2026-11-08. The latest recorded amendment to 40 CFR 136.3 is 2024-06-17. Re-check before relying on a specific table value.
- Drinking water certification follows EPA manual EPA 815-R-05-004, fifth edition, with two supplements. No newer edition was found.
- State rules differ. Texas, California, New York, Florida and other NELAP states each have their own report and record rules. This research did not review them.
- The TNI standard and ISO/IEC 17025 are sold standards. Statements here rely on public interpretations and summaries, marked as such, and are not a substitute for reading the standard.
- Certificate numbers on reports were researched 2026-11-12 for New York, Texas and Pennsylvania only (Pennsylvania through a 2015 draft and a summary of the current text). No source gives approved wording for a report that cannot mark which results a certificate covers, so the default statement is the project's own. A laboratory's phone, email and website on a report are general practice, not a cited rule. A subcontract laboratory's certificate number, which Pennsylvania asks for on the final report, is not recorded or printed.
- The starter files were read on 2026-11-12 from 40 CFR 136.3 Tables IB and II (eCFR current to 2026-11-10; section last amended 2024-06-17), EPA methods 200.7, 200.8, 245.1, 300.0, 350.1, 351.2, 353.2, 365.1, 410.4 and 180.1, and SW-846 Chapter Three (Update VI, 2018) with methods 6010D, 6020B and 7471B. A second reader then compared every value with the saved source text, and the corrections from that reading were applied. Standard Methods texts were not read: those entries carry only what the CFR says about them. The files hold no reporting limits, no soil tests (no source gives a unit) and no preparation methods, and "6 months" is entered as 180 days. Units are the ones Table IB names. The quality-control rows cover only the laboratory fortified blank and matrix recoveries and frequencies of EPA 200.7, 200.8, 245.1 and 300.0, with the method's conditions quoted beside each limit. The files are starting points: Table II is a Clean Water Act rule for aqueous samples, not a drinking water rule, and a state, permit or method can be stricter. The per-analyte holding rules added on 2026-11-14 rest on the Table II rows read on 2026-11-12, compared that day with the eCFR text current to 2026-11-12 (the eCFR lists a non-substantive reissue of the section on 2026-11-12, and a comparison of the two texts found only table markup differences; last amended 2024-06-17). That an analyte's rule replaces the method-wide rule, and that the method-wide starter rule carries the shortest limit, are the project's conventions, not a source's.
- Calculated results were researched on 2026-11-14. Rounding: NIST SP 811 (Guide to the SI) section B.7.1, read from the NIST page updated 2025-08-18, gives the half-to-even rule; NIST GLP 9 (NISTIR 6969, 2019) presents three options in common use (that rule, spreadsheet rounding, and rounding uncertainties up), says the laboratory should document which it uses and says not to round intermediate values. Both are metrology guidance, not an environmental rule: no federal source read here sets one rounding for laboratory results, so the product offers both and has no default. Solids by weight: USGS methods I-3765-85, I-1749-85 and I-3750-85 give solids in mg/L as 1,000 ÷ mL of sample × mg of residue and report whole numbers below 1,000 mg/L and three significant figures from there up; the texts were read from the National Environmental Methods Index. Standard Methods 2540 and EPA 160.2 were not read. The USGS suspended-solids method applies a correction for any loss shown by a blank, which the product does not do. That a dilution factor multiplies both the reading and the reporting limit is general practice, not verified against a source. The project's own conventions, not a source's: one calculation per test, a typed result refused where a rule is active, a calculated value below the reporting limit reported with a qualifier or as ND by the analyst, comparison of the rounded value with the limit, the choice between two roundings by the size of the value before rounding, and 50 significant digits carried before rounding.
- Preparation factors and dry weight were researched on 2026-11-14 from EPA Method 200.7, Revision 4.4 (1994), sections 11.3 and 12.3 to 12.6, and SW-846 Method 6010D, Revision 5 (July 2018), sections 11.5, 12.1 and 12.2 (both EPA files saved 2026-11-12; their equations are images and were read from the rendered pages), and from EPA's Contract Laboratory Program document "Equations utilized in conjunction with SOM01.2" (2007-08-22), Exhibit D, Low/Medium Volatiles, EQ. 6, 8a, 10 and 11 (the numbers differ in its other exhibits), read from an EPA web snapshot. The two methods differ: 6010D weighs the portion as received and divides by percent solids, 200.7 dries the portion first, so the product offers both as separate calculations for the laboratory to choose per test. EPA 200.7 section 12.4 rounds the solution concentration before the solids calculation; the product uses each reading as typed and rounds only the result, so a laboratory following that section types the rounded concentration. The CLP equations adjust a contract quantitation limit from a contract sample amount by the amount prepared, the dilution and the moisture, and EPA 200.7 section 12.3 speaks of a detection limit adjusted for the aliquot and dilutions. Neither is a rule for a laboratory's own reporting limit, so scaling that limit by the same factors stays general practice. The product takes the limit of the measured solution as a reading and scales it; it does not adjust the catalog limit from nominal amounts. The project's own conventions, not a source's: rounding the limit worked out by the test's rounding rule; requiring the dry-weight basis for a corrected result and the wet-weight basis for percent solids and moisture; typing the percent solids with its source, or choosing the sample's approved percent solids result, whose exact text and revision are kept; the three unit pairings offered (mg/L to mg/kg, ug/L to ug/kg, ug/L to mg/kg); refusing percent solids weights in which the dried sample weighs less than the dish or more than the sample as received; and reading the micro sign, the Greek mu and a plain u as one spelling of the same unit. Soil mechanics uses a water content that divides by the dry weight; that is a different quantity, it is not offered, and this note about it is general knowledge that was not checked against a source. Standard Methods 2540 G and the SW-846 preparation methods (3050B and others) were not read.
- Items marked "not verified" or "general practice" are common domain knowledge that should be confirmed against the method or state before they become hard rules.

The titration equations were read on 2026-11-15 in EPA Method 310.1 (issued 1971, editorial revision 1978), sections 6.2–6.3 and 7.1–7.2, and EPA Method 130.2 (editorial revisions 1978 and 1982), section 8. The low-alkalinity procedure describes concentrations below 20 mg/L and 100–200 mL portions; the worksheet does not infer suitability from the result. The pH 3.9 mineral-acid variant, low-hardness blank correction, burette refills and other titrations are outside this increment. Choosing a rounding, reporting limit, qualified method and acceptance criteria remains the laboratory’s work. The software checks the stated pH endpoint values without inventing a tolerance; it does not perform a titration or establish method qualification.

BOD arithmetic and seed-correction meaning were researched on 2026-11-15 from Washington Ecology publication 91e20, BOD checklist item 24, and Wisconsin DNR’s public BOD Seed and Method Details guidance. The seed correction is the oxygen demand attributable to added seed in that particular bottle, in mg/L; it is supplied with a source reference, not estimated by the application. Raw seed-control readings and their selection remain in the referenced laboratory record. No dilution-water blank correction is applied. The 2023 Wisconsin checklist discusses bottle depletion, residual oxygen and QC criteria, but this increment does not encode those thresholds or decide method eligibility. It requires nonnegative measured DO and correction, positive volumes, sample volume no greater than filled volume, an explicit selection and a reason for every excluded bottle. A selected bottle cannot have negative seed-corrected depletion; excluded bottles can retain that observation. These are product entry rules, not a claim of analytical acceptance. At least one complete selected bottle is required; all-bottles-fail bounds and exception reporting are outside this calculation. Setup/readout times and incubator records are not added as structured bottle fields. The result’s analysis start records setup time; further details belong in comments and the laboratory’s records. The US federal 40 CFR 136.3 Table IB and footnote 12 distinguish BOD5 from CBOD5 and their inhibitor treatment. The worksheet does not infer inhibition, validate incubation or claim current method approval. EPA 405.1 full text was not read and is not used as a current approval source.

### Primary sources

| Claim area | Source |
|---|---|
| Holding times, preservation, footnotes 4, 18, 22 | [40 CFR 136.3](https://www.ecfr.gov/current/title-40/part-136/section-136.3) |
| QC elements | [40 CFR 136.7](https://www.ecfr.gov/current/title-40/part-136/section-136.7) |
| Starter methods, analytes and QC recoveries | [EPA approved Clean Water Act chemical test methods](https://www.epa.gov/cwa-methods/approved-cwa-chemical-test-methods), [SW-846 compendium](https://www.epa.gov/hw-sw846/sw-846-compendium) |
| Rounding of calculated values | [NIST SP 811, Appendix B, section B.7](https://www.nist.gov/pml/special-publication-811/nist-guide-si-appendix-b-conversion-factors), [NIST GLP 9, 2019](https://www.nist.gov/system/files/documents/2019/05/14/glp-9-rounding-20190506.pdf) |
| Solids by weight | USGS methods (Techniques of Water-Resources Investigations, book 5, chapter A1) in the National Environmental Methods Index: [I-3765-85, suspended](https://www.nemi.gov/methods/method_pdf/5495/), [I-1749-85, dissolved](https://www.nemi.gov/methods/method_pdf/5473/), [I-3750-85, total](https://www.nemi.gov/methods/method_pdf/5493/) |
| Preparation factors, dry-weight results and percent solids | [EPA Method 200.7, Revision 4.4 (1994)](https://www.epa.gov/sites/default/files/2015-08/documents/method_200-7_rev_4-4_1994.pdf), [SW-846 Method 6010D, Revision 5 (2018)](https://www.epa.gov/sites/default/files/2015-12/documents/6010d.pdf) |
| Percent moisture and adjusted quantitation limits | [EPA Contract Laboratory Program, Equations utilized in conjunction with SOM01.2, 2007-08-22](https://19january2021snapshot.epa.gov/sites/static/files/2015-03/documents/som12_eq_guidance_08-22-07.pdf) |
| BOD bottle arithmetic and seed correction | [Washington Ecology publication 91e20](https://apps.ecology.wa.gov/publications/documents/91e20.pdf), [Wisconsin DNR BOD Seed](https://dnr.wisconsin.gov/topic/labCert/BODSeeding.html), [Wisconsin DNR Method Details](https://dnr.wisconsin.gov/topic/labCert/BODMethod.html), [Wisconsin BOD/CBOD checklist, 2023](https://dnr.wisconsin.gov/sites/default/files/topic/LabCert/BOD_Final_2023-11-23.pdf) |
| Titration equations | [EPA 310.1, archived method text](https://semspub.epa.gov/work/03/160260.pdf), [EPA 130.2, method text at NEMI](https://www.nemi.gov/methods/method_pdf/4684/) |
| MDL procedure | [40 CFR 136 Appendix B](https://www.ecfr.gov/current/title-40/part-136/appendix-Appendix%20B%20to%20Part%20136), [EPA MDL FAQ](https://www.epa.gov/cwa-methods/method-detection-limit-frequent-questions), [2017 rule](https://www.federalregister.gov/documents/2017/08/28/2017-17271/clean-water-act-methods-update-rule-for-the-analysis-of-effluent) |
| NPDES monitoring records and retention | [40 CFR 122.41(j)](https://www.ecfr.gov/current/title-40/part-122/section-122.41) |
| NPDES electronic reporting dates | [40 CFR 127.16](https://www.ecfr.gov/current/title-40/part-127/subpart-B/section-127.16) |
| Certified labs for drinking water | [40 CFR 141.28](https://www.ecfr.gov/current/title-40/part-141/section-141.28), [EPA certification manual page](https://www.epa.gov/dwlabcert/laboratory-certification-manual-drinking-water) |
| Amended reports | [European Accreditation interpretation of ISO/IEC 17025 7.8.8](https://european-accreditation.org/sp_accordion_faqs/45-2-question-on-amendments-to-test-reports-iso-iec-17025-clause-7-8-8-1/) |
| NELAP and TNI recognition | [TNI 2023 status report](https://nelac-institute.org/docs/comm/advocacy/Correspondence/State%20of%20National%20Accreditation%20%282023%29.pdf) |
| Chain of custody and receipt | [CLP Sampler's Guide 2020](https://www.epa.gov/sites/default/files/2021-03/documents/samplers_guide_clp_guidance_for_field_samplers_november_2020.pdf), [Region 4 sample management](https://www.epa.gov/sites/default/files/2015-06/documents/Sample-and-Evidence-Management.pdf), [MARLAP ch. 11](https://www.epa.gov/sites/default/files/2015-05/documents/402-b-04-001b-11-final.pdf) |
| Field custody records, receipt checks and signatures (read 2026-12-01; program guidance, scope noted per source) | [SW-846 Chapter Nine (waste sampling), Rev. 0, 1986, 9.2.2.7](https://www.epa.gov/sites/default/files/2015-10/documents/chap9_0.pdf), [EPA 815-R-05-004 (drinking water certification manual, 2005), Ch. IV 6.2–6.6 and Appendix A](https://nepis.epa.gov/Exe/ZyPDF.cgi?Dockey=30006MXP.txt), [EPA Region 4 field procedure FSBPROC-005-R6 (2024), 2.5.1](https://www.epa.gov/sites/default/files/2015-06/documents/Sample-and-Evidence-Management.pdf), [40 CFR Part 3 (CROMERR), 3.1 and 3.3](https://www.ecfr.gov/current/title-40/part-3), [EPA Latitude/Longitude Data Standard, 2006](https://www.epa.gov/sites/default/files/2015-06/documents/latlongstandard-v2a_10022014.pdf), TNI 2016 EL-V1M2 5.5 and 5.8 clause numbers via the [NY ELAP checklist, 2023-11-22](https://www.wadsworth.org/sites/default/files/WebDoc/NYSELAP_QSChecklist_Final_11222023.pdf) (standard text not read) |
| Role dashboard indicators: management review inputs, monitoring the validity of results, sample acceptance (read 2026-12-09; clause numbers and topics only, standard text not read) | TNI 2016 EL-V1M2 4.15.1, 5.8.6 and 5.9.1 via the [NY ELAP quality systems checklist, 2023-11-22](https://www.wadsworth.org/sites/default/files/WebDoc/NYSELAP_QSChecklist_Final_11222023.pdf), [ISO/IEC 17025:2017](https://www.iso.org/standard/66912.html) 7.7.1 and 8.9.2 |
| App store licence terms | [FSF, More about the App Store GPL enforcement, 2010](https://www.fsf.org/blogs/licensing/more-about-the-app-store-gpl-enforcement) |
| Laboratory identity and certificate numbers on reports | [NY ELAP quality systems checklist, 2023-11-22](https://www.wadsworth.org/sites/default/files/WebDoc/NYSELAP_QSChecklist_Final_11222023.pdf), [NY ELAP Certification Manual Item 132, 2024-02-12](https://www.wadsworth.org/sites/default/files/2024-02/Item_132-07.pdf), [TCEQ laboratory accreditation, modified 2026-09-18](https://www.tceq.texas.gov/agency/qa/env_lab_accreditation.html), [25 Pa. Code 252.705](https://www.pacodeandbulletin.gov/Display/pacode?file=/secure/pacode/data/025/chapter252/s252.705.html) |
| EDD formats | [EarthSoft EQuIS lab guide, Oct 2024](https://earthsoft.com/wp-content/uploads/2024/10/EQuIS-EDD-Quick-Reference-Guide-for-Laboratories-2024.pdf), [NYSDEC EDD v5, May 2024](https://dec.ny.gov/sites/default/files/2024-05/eddmanualnewv2024.pdf), [EPA SEDD](https://www.epa.gov/clp/staged-electronic-data-deliverable-sedd), [CA GeoTracker EDF 1.2i](https://geotracker.waterboards.ca.gov/regulators/library/5878544449/LAB_EDF_FormatSpecs_rev11_2023-08-11.pdf), [EPA WQX](https://www.epa.gov/waterdata/water-quality-data-upload-wqx) |
