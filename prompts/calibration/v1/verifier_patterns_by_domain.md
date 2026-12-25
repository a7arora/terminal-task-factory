# Verifier Patterns by Domain

## Systems / CLI / Services

- Invoke the real entrypoint and check exit status, required output shape, and malformed-input behavior; parse outputs so equivalent formatting remains valid.
- Exercise requests while the service is under load, check response correctness and liveness separately, then measure throughput over a sustained window; accept any implementation meeting both behavior and speed targets.
- For stateful command protocols, verify the triggering transition and subsequent observable behavior rather than matching internal implementation details.

## Code Repair / Migrations / Applications

- Test independent symptoms at component boundaries and end-to-end; assert calculations and safety invariants so repairs may reorganize code freely.
- Replay user workflows through the launched application and check visible state, validation, persistence, and guarded transitions; allow different internal schemas when behavior matches.
- For constrained storage or recovery repairs, check ordering, detachment, mutation isolation, and scaling properties across varied scenarios instead of requiring one internal algorithm.

## ML / Statistics / Data Inference

- Check estimator properties on controlled inputs, then evaluate stable and shifted distributions; numerical tolerances preserve valid implementations while catching biased or degenerate estimators.
- Calibrate thresholds on separate samples and score held-out data; do not reuse evaluation examples during calibration.
- Convert entity clusters into pairwise claims and score precision and recall separately, including a confusable subgroup; accept alternate cluster labeling when pair relations are equivalent.
- Reproduce training under a fixed workload and time budget, then check causal outputs and independent validation quality; permit model designs that meet the same contract.

## Scientific / Numerical / Simulation

- Independently reconstruct derived reference quantities and compare canonical values, coordinate mappings, and final selections with domain-appropriate tolerances.
- Recompute dynamics on smooth trajectory interiors and check integration, force balance, contact, and actuator limits; avoid rejecting valid trajectories for boundary transients.
- Check financial or physical calculations by component and by accounting identities, with stated tolerances for amounts; accept different calculation organization when totals and invariants agree.
- Run alternate configurations and test all required phases or cases so a valid result must generalize beyond the visible example.

## Optimization / Geometry / Hardware

- Reconstruct physical paths from waypoints, validate boundaries, obstacles, intersections, and separation, then score only feasible candidates; accept any route meeting the cost threshold.
- Compare generated native models against geometric and parametric invariants while checking the editable feature structure; allow equivalent feature trees that produce the required solid.
- Compile and simulate hardware, compare output behavior on independent programs or images, then check synthesis and timing/resource limits; do not require a single RTL organization.
- Separate feasibility from objective quality: score path length or resource use only after all safety, geometry, and functional requirements pass.
