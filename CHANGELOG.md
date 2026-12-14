# Changelog

## 0.22.1 (2026-12-14)

## What's Changed
* chore(main): release titiler-openeo-chart 4.1.0 by @github-actions[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/525
* chore(deps): bump soupsieve from 2.9 to 4.0 by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/550
* chore(deps): bump mistune from 3.3.3 to 3.3.4 by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/549
* chore(deps): bump the all group across 1 directory with 2 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/548


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.22.0...v0.22.1

## 0.22.0 (2026-12-03)

## What's Changed
* chore(main): release titiler-openeo-chart 4.0.0 by @github-actions[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/490
* feat(docs): add ADR 0014 for vector data cubes and output formats by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/493
* fix(ci): add 'io' and 'stac' to allowed scopes in PR title validation by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/507
* build(docker): build psycopg2 from source against Wolfi's libpq by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/523
* fix(api): log 4xx errors as warnings without a traceback by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/519
* fix(helm): label the API pods app.kubernetes.io/component=api by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/520
* docs: correct which titiler-openeo versions create tables at startup by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/521
* fix(auth): accept basic-auth tokens whose base64 contains "/" by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/522
* ci(docker): publish amd64 and arm64 images as one index by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/524
* feat(processes): add VectorCube and return it from aggregate_spatial by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/501
* feat(processes): add raster_to_vector and its alias vectorize by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/502
* feat(io): add GeoParquet, GeoPackage, FlatGeobuf and Shapefile output by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/505
* feat(io): load_geojson and vector input for load_url by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/506
* feat(processes): add vector_reproject, vector_buffer and filter_vector by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/508
* feat(processes): add vector_to_raster by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/509
* feat(processes): add clear errors for vector data cubes in raster processes by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/510
* feat(processes): support vector data cubes in generic processes by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/513
* feat(processes): support two vector data cubes in merge_cubes by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/514
* feat(processes): add filter_spatial and apply_polygon by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/515
* docs: add vector data cube page and demo notebooks by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/516
* feat(helm): add extraVolumes and extraVolumeMounts by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/477
* chore(deps): bump the docker group across 1 directory with 2 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/518
* ci: stop grouping Dependabot security updates by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/528
* chore(deps): bump the all group across 1 directory with 5 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/529
* fix: fail fast on cyclic UDP references by @arjxn-py in https://github.com/sentinel-hub/titiler-openeo/pull/385


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.21.0...v0.22.0

## 0.21.0 (2026-11-12)

## What's Changed
* build(docker): move the image to Wolfi and Python 3.14 by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/476
* chore(deps): bump the all group across 1 directory with 4 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/484
* chore(deps): bump the docker group with 2 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/486
* chore(deps): bump the security group across 1 directory with 12 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/487
* ci: scan the image with Trivy and rebuild it nightly by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/478
* fix(helm): default image tag to v<appVersion> by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/482
* chore(main): release titiler-openeo-chart 3.2.0 by @github-actions[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/483
* fix(helm)!: pass basic-auth users in the variable the app reads by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/480
* fix(auth)!: remove the built-in basic auth user by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/481
* fix(docker): give the smoke test and docker compose a basic auth user by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/492
* fix(store)!: create the PostgreSQL schema in a Helm Job, not at import by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/479
* fix(helm): pin the init-store busybox image and make it configurable by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/488
* chore(deps): bump chainguard/wolfi-base from `771146c` to `24f549a` in the docker group by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/489
* feat(auth): add configurable OIDC provider ID and grant types by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/494
* fix(auth): refuse OIDC settings that openEO clients cannot use by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/495
* chore(deps): bump the security group across 1 directory with 6 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/491
* fix(auth): answer a rejected OIDC token with TokenInvalid by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/496
* fix(auth): read OIDC list settings given as a JSON array by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/497
* refactor(helm): render the OIDC and pool env settings through one helper by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/498


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.20.0...v0.21.0

## 0.20.0 (2026-10-28)

## What's Changed
* feat(processes): add is_nodata and array_contains processes by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/429
* chore(main): release titiler-openeo-chart 3.1.0 by @github-actions[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/424
* fix(api): return the service creation time in `created` by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/431
* feat(store): add concurrent startup and user tracking tests for SQLAlchemy by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/432
* fix(api): use gsd as a resolution only in a projected CRS by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/435
* fix(api): merge_cubes temporal broadcast, array_element over time, date labels by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/442
* fix(api): vector cube output as JSON/GeoJSON, with an output format registry by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/443
* fix(processes): enhance aggregate_spatial to handle multi-band vector cubes and output CSV format by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/446
* fix(api): enhance load_collection to support GeoJSON spatial extents and mask outside polygons by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/447
* fix(processes): fix reducer callbacks issues + context passing via refactor by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/450
* fix(api): mirror cube:dimensions bands in collection summaries by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/451
* feat(processes): add new processes for logical operations, slope calculation, and data manipulation by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/456
* fix(api): enhance parameter validation to accept null for nullable required parameters by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/457
* chore(deps): bump helm/kind-action from 1.15.0 to 1.15.1 in the all group by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/454
* fix(api): add CORS header tests and improve error handling by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/461
* fix(processes): ensure stack band names are preserved and correctly assigned to images by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/460
* feat(api): add GET /collections/{collection_id}/queryables (#466) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/467
* feat(api): implement cooperative cancellation for request work by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/471
* chore(deps): bump the all group with 4 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/468
* fix(processes): handle STAC items with a null datetime by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/473
* fix(api): implement NODATA handling from Special_Values in Sentinel-2 plugins by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/464
* fix(deps): bump vulnerable dependencies and keep uv.lock in step with releases by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/475
* feat(api): one reader seam for backends (#379) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/462
* feat(store): add ADR 0012 for user-defined process IDs uniqueness per user by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/470


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.19.0...v0.20.0

## 0.19.0 (2026-10-08)

## What's Changed
* chore(main): release titiler-openeo-chart 3.0.2 by @github-actions[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/418
* feat: enhance Microsoft Entra ID OIDC support for multi-tenant scenarios by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/423
* fix(api): mint one SAS token per container at a time by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/426
* fix: fix CI race condition in curl output handling by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/428
* feat(api): refactor scale and offset handling for collections by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/427


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.18.3...v0.19.0

## 0.18.3 (2026-10-06)

## What's Changed
* chore(main): release titiler-openeo-chart 3.0.1 by @github-actions[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/399
* fix(store): refactor tests and expose user_id in stores by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/411
* fix(store): add SQLAlchemy connection pool configuration and tests by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/412
* docs: add link to S3 keys manager by @martinRenou in https://github.com/sentinel-hub/titiler-openeo/pull/420
* chore(deps): bump the all group across 1 directory with 5 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/407

## New Contributors
* @martinRenou made their first contribution in https://github.com/sentinel-hub/titiler-openeo/pull/420

**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.18.2...v0.18.3

## 0.18.2 (2026-09-11)

## What's Changed
* chore(deps): bump developmentseed/container-registry-cleanup from 0.2.2 to 0.2.3 in the all group by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/400
* fix(helm): security context. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/402


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.18.1...v0.18.2

## 0.18.1 (2026-09-04)

## What's Changed
* chore(main): release titiler-openeo-chart 3.0.0 by @github-actions[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/279
* ci: drop GitHub Pages chart publishing, keep OCI only by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/395
* fix: resolve a multi-band asset's own STAC name, not just its common name by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/398


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.18.0...v0.18.1

## 0.18.0 (2026-08-25)

## What's Changed
* fix(api): keep GET /services/{service_id} Bearer-only per spec by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/373
* fix(ci): skip docker push for fork PRs instead of failing by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/376
* feat: resolve user-defined process references at execution time by @arjxn-py in https://github.com/sentinel-hub/titiler-openeo/pull/370
* feat(api): mediated asset access for Microsoft Planetary Computer by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/371
* feat(auth): harden OIDC so Microsoft Entra ID works by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/372
* chore(deps): bump the all group across 1 directory with 3 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/369
* ci: replace dead PyPI publish job with break-glass manual publish by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/380
* fix: make the positional bands fallback reachable by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/378
* fix(deps): relax starlette-cramjam upper bound to <1.0 by @arjxn-py in https://github.com/sentinel-hub/titiler-openeo/pull/388
* chore(deps): bump the all group with 2 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/386
* refactor!: sign asset hrefs at ingest instead of threading a signer by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/382
* feat(api): resolve bands published inside one STAC asset by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/384
* ci: bump container-registry-cleanup to v0.2.2, restore images it wrongly deleted by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/390
* ci: run restore images for all release images. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/391
* ci: add tags their containers to be rebuilt. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/392
* ci: formatting fixes for rebuild script. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/393

## New Contributors
* @arjxn-py made their first contribution in https://github.com/sentinel-hub/titiler-openeo/pull/370

**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.17.0...v0.18.0

## 0.17.0 (2026-08-10)

## What's Changed
* fix: save_result GTiff preserves data instead of uint8/RGB by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/297
* fix: load_collection no longer silently caps items at 100 by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/302
* fix: make /healthz async so liveness isn't starved under load by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/303
* docs: add concurrency & memory usage audits for titiler-openeo by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/306
* feat: implement array_apply function to apply processes to array elements by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/313
* feat: array_apply over temporal dimension + thread pool by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/315
* fix: evaluate callbacks exactly once + graph integration tests by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/316
* perf: free process-graph intermediates during evaluation by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/311
* fix: forward enclosing scope to array_apply callbacks + realized arrays by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/317
* fix: preserve nodata masks when stacking arrays by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/318
* fix: aggregators reduce over the leading axis, not globally by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/319
* perf: compute float math in float32 (promote integer inputs) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/309
* fix: evaluate the bands callback once over a multi-temporal stack by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/320
* feat: apply STAC raster:scale/offset (per band) on read by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/322
* fix: validate ignore_nodata as boolean (clear error, not numpy crash) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/321
* fix: bound & document GDAL/VSI native caches by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/310
* fix: collapse temporal axis into bands for target_dimension by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/323
* fix: recompute reducer per interval (fixes identical/grayscale periods) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/324
* feat: add rename_labels by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/325
* feat: add resample_cube_spatial; unify spatial resampling by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/326
* fix: normalize RasterStack timestamps to naive UTC at creation by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/327
* fix: set band_descriptions for type=bands/spectral by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/328
* fix: sentinel key + band labels for multi-sensor feature fusion by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/329
* fix: apply dimension target collapse by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/330
* fix: accept band names and support target_band by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/332
* fix: resolve band names against rio-tiler _b<n> suffix by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/333
* chore(deps): bump the all group across 1 directory with 9 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/335
* fix: drop stale band labels so single-band cubes merge by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/337
* docs: sar backscatter design decision + Phase 0 prototype by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/339
* docs: correct product-type finding; gate on capability not identity by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/341
* feat: annotation parsing and asset fetching (Phase 1, increment 1/4) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/342
* fix: warp GCP datasets from their real GCPs, not a collapsed affine by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/344
* feat: geocode and calibration for sar_backscatter (Phase 1, increment 2/4) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/346
* feat(processes): implement sar_backscatter (Phase 1, increment 3/4) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/347
* docs: add SAR backscatter user docs and catalogue-contract test (increment 4/4) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/349
* perf: stream ndvi/ndwi to bound the within-node peak by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/312
* chore(deps): bump the all group with 4 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/336
* ci: make rebuild-release-images manual-only by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/350
* fix: emit structured, spec-conformant openEO errors from process failures by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/351
* fix: ignore fabricated proj:* metadata for GCP-referenced SAR items by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/352
* docs(api): band sources — derive cube bands from non-raster STAC assets by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/353
* feat(api): discover derived bands from non-raster STAC assets [1/N] by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/354
* feat(api): noiseBandReader end to end [2/N] by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/356
* feat(api): calibrationBandReader for the remaining bands [3/N] by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/357
* docs(api): settle the reader-requirement channel unknowns (increment 4) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/358
* feat(api): reader-requirement planner (increment 5) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/359
* feat(api): sar_backscatter convergence (increment 6) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/360
* docs(api): document calibration bands, close out ADR 0002 (increment 7) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/361
* fix(api): enhance service access control and authorization checks by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/363
* fix: add band summaries derivation from item_assets metadata by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/365
* feat: enhance band summary generation to maintain unique asset names per resolution by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/366
* feat(api): sentinel-2 view/sun angle bands by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/364


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.16.5...v0.17.0

## 0.16.5 (2026-06-21)

## What's Changed
* fix: merge_cubes handles mixed tz-aware/naive datetime keys by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/294


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.16.4...v0.16.5

## 0.16.4 (2026-06-21)

## What's Changed
* fix: accept TemporalIntervals in aggregate_temporal by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/292


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.16.3...v0.16.4

## 0.16.3 (2026-06-21)

## What's Changed
* fix: seed pixel-selection band count from the realized image by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/290


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.16.2...v0.16.3

## 0.16.2 (2026-06-21)

## What's Changed
* fix: accept TemporalInterval extent from the graph parser by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/288


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.16.1...v0.16.2

## 0.16.1 (2026-06-21)

## What's Changed
* perf: concurrently prefetch in-interval slices by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/286


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.16.0...v0.16.1

## 0.16.0 (2026-06-19)

## What's Changed
* ci: exclude nested CHANGELOG.md files from markdownlint by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/272
* chore(main): release titiler-openeo-chart 2.0.0 by @github-actions[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/238
* fix: correct default image tag format in deployment.yaml by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/276
* fix: remove deprecated load_collection_and_reduce process by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/277
* fix: add semver Docker tags on release (0.x.y, 0.x, 0, latest) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/278
* feat: add filter_temporal openEO process by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/282
* feat: add mask openEO process by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/283


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.15.0...v0.16.0

## 0.15.0 (2026-06-15)

## What's Changed
* fix: resolve ParameterReference objects in context for callbacks by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/257
* fix: nested resolution by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/259
* feat: add logical OR operation by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/260
* fix: update context parameter type to Optional[Any] as per spec by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/261
* fix: align if_ operands with leading spectral dimension by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/262
* chore(deps): bump the all group across 1 directory with 9 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/263
* feat: add validation for saving multi-slice RasterStack to single-frame formats by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/264
* feat: add /healthz and /readyz endpoints with backend health checks by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/269
* feat(helm)!: publish chart to ghcr OCI and make postgres DSN GitOps-compatible by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/267
* ci: ignore release-please PRs in title validation by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/270
* refactor: remove /readyz response cache by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/271


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.14.1...v0.15.0

## 0.14.1 (2026-04-01)

## What's Changed
* fix: reproject bbox to output CRS before calculating dimensions by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/248
* fix: update openeo-pg-parser-networkx dep by @vincentsarago in https://github.com/sentinel-hub/titiler-openeo/pull/249


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.14.0...v0.14.1

## 0.14.0 (2026-03-31)

## What's Changed
* chore(main): release titiler-openeo-chart 1.1.0 by @github-actions[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/197
* ci: gitHub Actions to commit SHAs (coordination#239) by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/235
* style: remove trailing white space by @vincentsarago in https://github.com/sentinel-hub/titiler-openeo/pull/237
* chore(deps): bump the all group across 1 directory with 6 updates by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/236
* feat: update openeo dependencies and add python3.13 by @vincentsarago in https://github.com/sentinel-hub/titiler-openeo/pull/239
* feat: add aggregate_temporal openEO process by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/240
* feat: add `merge_cubes` openEO process by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/241
* ci: use python trusted publishing by @vincentsarago in https://github.com/sentinel-hub/titiler-openeo/pull/242
* fix: refactor _value_to_openeo_name — dict should not default to 'datacube' by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/247
* feat: implement mask_polygon openEO process by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/246


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.13.0...v0.14.0

## 0.13.0 (2026-03-24)

## What's Changed
* docs: add openeo-titiler logos by @zacdezgeo in https://github.com/sentinel-hub/titiler-openeo/pull/223
* fix: set titiler requirement upper limit by @vincentsarago in https://github.com/sentinel-hub/titiler-openeo/pull/226
* fix: update versioning in CI and deployment configurations by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/230
* fix: helm chart default version for docker container. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/229
* feat: update for titiler 2.0 and rio-tiler 9.0 by @vincentsarago in https://github.com/sentinel-hub/titiler-openeo/pull/227
* fix: handle non-compliant STAC collection summaries by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/233


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.12.0...v0.13.0

## 0.12.0 (2026-02-03)

## What's Changed
* fix: add version extraction from tags in CI workflow by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/209
* refactor: spectral dimension reduction to unify handling by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/211
* ci: relied on container-registry-cleanup instead of custom script. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/214
* feat: make LazyRasterStack truly lazy with deferred task execution by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/215
* fix: update resample_spatial method to use OpenEO string alias by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/217
* refactor: unify ImageRef class and complete RasterStack documentation by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/216
* feat: add target_crs parameter to load_collection for native CRS preservation by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/219
* fix: update validate_process_graph to use ProcessGraphValidation model by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/220
* fix: correct multi-tile mosaic termination by removing cutline_mask from individual tiles by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/222


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/titiler-openeo-v0.11.0...titiler-openeo-v0.12.0

## 0.11.0 (2026-01-23)

## What's Changed
* fix: implement dynamic cache control middleware and add comprehensive tests by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/207


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/titiler-openeo-v0.10.2...titiler-openeo-v0.11.0

## 0.10.2 (2026-01-23)

## What's Changed
* perf: enhance cache control settings for tile endpoints and update version by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/205


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/titiler-openeo-v0.10.1...titiler-openeo-v0.10.2

## 0.10.1 (2026-01-23)

## What's Changed
* fix: pydantic validation error. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/200
* fix: skip non-existent special OpenEO args in parameter resolution by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/203
* fix: cutline aggregation by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/204


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/titiler-openeo-v0.10.0...titiler-openeo-v0.10.1

## 0.10.0 (2026-01-23)

## What's Changed
* feat: manage multi-packages Python/Helm chart in monorepo setup by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/190
* fix: helm chart image tag from release. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/191
* chore(deps): update openeo-pg-parser-networkx dependency and remove shapely usage by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/194
* fix: streamline and fix reductions by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/193
* build: clean-up container registry. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/192
* fix: update release-please configuration to exclude specific paths by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/196
* fix: fix and improve parameter handling in core.py by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/199


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/titiler-openeo-v0.9.1...titiler-openeo-v0.10.0

## 0.9.1 (2026-01-22)

## What's Changed
* fix: permissions to push docker image. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/188


**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.9.0...v0.9.1

## 0.9.0 (2026-01-21)

## What's Changed
* revert: setuptools_scm changes and add release-please automation by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/168
* Bump actions/checkout from 5 to 6 in the all group by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/153
* ci: improve release please pipeline by @lhoupert in https://github.com/sentinel-hub/titiler-openeo/pull/170
* fix: permission for user store with explicit uid. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/171
* fix: revert version in release-please manifest to 0.8.0 by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/172
* fix: include-component-in-tag to false by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/173
* fix: fix release please config by @Copilot in https://github.com/sentinel-hub/titiler-openeo/pull/175
* fix: configure release-please to use python type for __init__.py by @Copilot in https://github.com/sentinel-hub/titiler-openeo/pull/176
* fix: change release-please extra-files type from python to generic by @Copilot in https://github.com/sentinel-hub/titiler-openeo/pull/177
* refactor: move version to pyproject.toml per PEP-621 by @Copilot in https://github.com/sentinel-hub/titiler-openeo/pull/178
* fix: validation openeo-test-suite WP3 by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/28
* fix: audience claim list. by @pantierra in https://github.com/sentinel-hub/titiler-openeo/pull/180
* chore: bump amannn/action-semantic-pull-request from 5 to 6 in the all group by @dependabot[bot] in https://github.com/sentinel-hub/titiler-openeo/pull/179
* fix: revert Docker build changes from PR #153 by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/183
* fix: parameter resolution in nested process graphs for STAC API filtering by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/181
* fix: conditional logic for publishing jobs in CI workflow by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/184
* fix: enhance parameter resolution for BoundingBox and TemporalInterval types by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/185
* fix: parameter resolution with ParameterReference objects (Issue #186) by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/187
* feat: optimize reduce_dimension to use PixelSelectionMethod for supported reducers by @emmanuelmathot in https://github.com/sentinel-hub/titiler-openeo/pull/182

## New Contributors
* @lhoupert made their first contribution in https://github.com/sentinel-hub/titiler-openeo/pull/170
* @Copilot made their first contribution in https://github.com/sentinel-hub/titiler-openeo/pull/175

**Full Changelog**: https://github.com/sentinel-hub/titiler-openeo/compare/v0.8.0...v0.9.0
