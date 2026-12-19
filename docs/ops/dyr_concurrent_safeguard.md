# How does controller admission work?

The wrapper resolves the operator and canonical analysis root. Its admission lease coordinates controllers while checking ownership. When a controller is already active, use `day-monitor` to inspect it before deciding whether to resume work. Retain the same analysis root for a dry run and its live continuation.

The randomized launch delay staggers starts. It provides no ownership guarantee. The explicit bypass skips the admission check and emits a warning. It leaves any existing controller in place.
