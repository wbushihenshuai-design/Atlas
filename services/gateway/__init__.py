"""Gateway microservice: authentication, rate limiting, routing, client SSE and legacy adaptation.

The gateway owns no domain logic (G0 §3). It reverse-proxies the frozen legacy
surface to the M1 monolith (strangler pattern) and routes `/api/v1` to the run /
model / tools / memory / artifacts owners using only frozen contract DTOs.
"""