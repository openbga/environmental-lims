---
date: 2026-12-15
type: fixed
impact: low
title: Correcting other receipt observations keeps the temperature as it was read
area: Samples
pr: 247
link: receipt:sample-list
---
Correct receipt observations now starts with the cooler temperature as it was read, such as 7.8 rather than 7.800, and a correction that leaves the temperature alone no longer rewrites its text. The correction history and the client's receipt copy no longer show a temperature change nobody made.
