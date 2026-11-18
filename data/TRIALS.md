# Trial source data (fetched by the commander on 2026-11-18)

- `trials.raw.json` — 154 registry records from the EviMed evidence-search API (`/review/api/clinical-trial`):
  ChiCTR (`registry: 0`, queries 前列腺癌 since 2022, 前列腺癌术后尿失禁, 前列腺癌 内分泌治疗) and ClinicalTrials.gov
  (`registry: 1`, queries "prostate cancer" since 2022, "prostatectomy incontinence" since 2020). Fields: title, registrationNo,
  status, phase, conditions, interventions, url, sampleSize, studyType, registrationDate.
- `trials.ctgov.json` — for the 53 ClinicalTrials.gov records whose status is recruiting / not yet recruiting / active,
  the ClinicalTrials.gov API v2 protocol sections (identification, status, conditions, design, eligibility with full
  inclusion/exclusion text, contacts/locations), keyed by NCT id.
- ChiCTR eligibility text is not included (ChiCTR project pages refuse automated reads); ChiCTR trials may be used with
  criteria derived from the title and conditions only, and must be marked as such.
