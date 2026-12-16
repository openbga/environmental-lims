---
date: 2026-12-15
type: added
impact: high
title: Apply a thermometer's correction to the temperature recorded at receipt
area: Samples
pr: 247
link: receipt:sample-list
---
A thermometer's calibration in the equipment register can now carry its correction in °C. At receipt, choose the thermometer in Thermometer from the register: the receipt keeps the temperature exactly as read, the correction of its accepted calibration and the corrected temperature, and the preservation screen judges the unrounded corrected value. New report versions print all three; issued reports, receipt copies for clients and samples received earlier are unchanged.

## Technical notes

Migrations `laboratory.0004_thermometer_correction` and `receipt.0017_receipt_thermometer_correction` add empty columns and two check constraints; no existing row is rewritten, so earlier receipts keep their reading, preservation screen finding and recorded assessments. Reversing either migration is refused once a calibration carries a correction or a receipt names a register thermometer, including as part of reversing an earlier migration; keep the schema when rolling back the application. The synthetic demo seed adds two receipt thermometers (DEMO-TH-01 without a correction, DEMO-TH-02 with +0.06 °C).
