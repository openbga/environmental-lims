---
date: 2026-12-15
type: fixed
impact: low
title: Keep corrected precision on receipt readings
area: Samples
pr: 254
link: receipt:sample-list
---
Correcting a cooler reading from 7.8 to 7.80 now keeps the extra decimal place in history and on the client’s receipt copy. Changing only the thermometer still preserves the original reading.
