---
tags: [meeting, roadmap]
---
# Roadmap meeting 2024-09-12

Attendees: Lena (PM), Omar, Kai, me.

## Discussion
Mobile app usage keeps growing; the web dashboard is slow for large accounts.
Omar wants to rewrite the reporting service; Kai prefers caching first.

## Decisions
- Q4 focus: dashboard performance, not new features.
- Add a read replica and query caching before any rewrite.
- Mobile offline mode moves to Q1 2025.

## Action items
- Kai: benchmark the slowest five reports by 2024-09-20.
- Me: draft the caching design doc.
