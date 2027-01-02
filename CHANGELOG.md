# Changelog — nthlayer-workers (Tier 2)

This file narrates the build sequence behind the initial state of this repository,
in prose. The repository was created from working code that had been developed
across the ecosystem under the v1.5 epic plan; we did not reconstruct phase-by-phase
git history because that history did not exist as commits at the time the work
was being done. This narrative is the honest substitute.

## [9.8.0](https://github.com/rsionnach/nthlayer-workers/compare/v9.7.0...v9.8.0) (2027-01-02)


### Features

* **correlate:** report the tokens a summary costs (opensrm-8o6.8) ([a7a1e9c](https://github.com/rsionnach/nthlayer-workers/commit/a7a1e9cca467b791a398c977e5394082560a0dc3))


### Bug Fixes

* **learn:** a threshold breach is not an SLO's (opensrm-gl7r) ([429183e](https://github.com/rsionnach/nthlayer-workers/commit/429183ec8cafba3e76c7069bbf6ef2cae5b01a8c))
* report a cancelled summary's model call (opensrm-8o6.8) ([e7aa118](https://github.com/rsionnach/nthlayer-workers/commit/e7aa1183e4270663cabef4bb8c1652eb1c3c7c98))


### Code Refactoring

* **measure:** one result for a threshold run (opensrm-gl7r) ([479f911](https://github.com/rsionnach/nthlayer-workers/commit/479f911891814c3547b75eab239696aa39e4e02d))

## [9.7.0](https://github.com/rsionnach/nthlayer-workers/compare/v9.6.0...v9.7.0) (2027-01-02)


### Features

* **correlate:** judge latency promises (opensrm-wr7nr) ([e7b6f35](https://github.com/rsionnach/nthlayer-workers/commit/e7b6f35253882366aab6d3ef319443c1074090fc))


### Bug Fixes

* **correlate:** a zero share is not a measurement (opensrm-wr7nr) ([fccaf07](https://github.com/rsionnach/nthlayer-workers/commit/fccaf07e8b1425bd85cf4f7e2abe3c3464942fc0))
* **gate:** look at every reading fetched (opensrm-4jas) ([787ae03](https://github.com/rsionnach/nthlayer-workers/commit/787ae03af438b5944a7a3387788f8b1993560811))


### Documentation

* a new histogram bucket reads low at first (opensrm-wr7nr) ([4e1a1cc](https://github.com/rsionnach/nthlayer-workers/commit/4e1a1cc05ab14fb826971e0ebdfdfcc3b4948108))

## [9.6.0](https://github.com/rsionnach/nthlayer-workers/compare/v9.5.0...v9.6.0) (2027-01-01)


### Features

* **respond:** tell Slack of incidents under serve (opensrm-c99de) ([034adcc](https://github.com/rsionnach/nthlayer-workers/commit/034adcc0ae277b08238c13d5df70811ade825db0))


### Bug Fixes

* **learn:** say why core did not answer (opensrm-c99de) ([590d721](https://github.com/rsionnach/nthlayer-workers/commit/590d721d13ae5598c2282e66ab6244c0f4e854cc))


### Code Refactoring

* ask common whether core lets us write (opensrm-rjzj) ([da157d5](https://github.com/rsionnach/nthlayer-workers/commit/da157d58a0fd3ec6d26e9b58a38ab86bfab5871e))
* **respond:** one rule for when a run is done (opensrm-g0ov) ([a0331c9](https://github.com/rsionnach/nthlayer-workers/commit/a0331c9c871caaf8e19bacf838b9e7b49d8490f7))

## [9.5.0](https://github.com/rsionnach/nthlayer-workers/compare/v9.4.0...v9.5.0) (2027-01-01)


### Features

* **learn:** count what a sweep reads, set the expiry cap (opensrm-sacr) ([ad95870](https://github.com/rsionnach/nthlayer-workers/commit/ad95870a84a96a26afbfcedf07436950d0369b4d))


### Bug Fixes

* record ids that core can address (opensrm-a62mf) ([20fa460](https://github.com/rsionnach/nthlayer-workers/commit/20fa460ba99d1daba26f48409bf32df1d3854236))
* **respond:** no Slack buttons that nothing handles (opensrm-yrvt) ([61c1027](https://github.com/rsionnach/nthlayer-workers/commit/61c10273d3e84e07cadcafb4e46fdb216f798cef))

## [9.4.0](https://github.com/rsionnach/nthlayer-workers/compare/v9.3.0...v9.4.0) (2027-01-01)


### Features

* quieter lease requests that say why they failed (opensrm-ekl8) ([d4ce2a7](https://github.com/rsionnach/nthlayer-workers/commit/d4ce2a78f181e862e0402a200ce4af94054ccac4))
* the change feed's log names the module, and says each failure and its end once (opensrm-ok7qm) ([ef8058a](https://github.com/rsionnach/nthlayer-workers/commit/ef8058ac297269beff0879ae8a96419c4f8058a7))


### Bug Fixes

* a dropped read of a stored verdict waits, and is not handed to a person (opensrm-t21p) ([0dc440c](https://github.com/rsionnach/nthlayer-workers/commit/0dc440ccba02fd9aad0cbdc20302ebca88f91d15))
* a proxy's page is no longer read as an empty list (opensrm-ok7qm) ([7a900ae](https://github.com/rsionnach/nthlayer-workers/commit/7a900aea81aa41fe7b6872bcad5d25a0093853a0))
* a snapshot core already holds is not logged as a failure, and --modules names the components (opensrm-oo4t) ([c86ed8b](https://github.com/rsionnach/nthlayer-workers/commit/c86ed8bc2faef8ab069019dbf22424d8ec7bd4bb))

## [9.3.0](https://github.com/rsionnach/nthlayer-workers/compare/v9.2.1...v9.3.0) (2027-01-01)


### Features

* correlate correlate takes --max-tokens (opensrm-s6f4m) ([8e34f90](https://github.com/rsionnach/nthlayer-workers/commit/8e34f90ec797cc472f9e19fc54f0c342e05a50be))


### Bug Fixes

* give correlate's model calls more time and room to answer (opensrm-s6f4m) ([d71491e](https://github.com/rsionnach/nthlayer-workers/commit/d71491ec55b1d2fa2262d708caaf4d38a8f62ae0))
* price the current models in measure's cost (opensrm-s6f4m) ([53a075a](https://github.com/rsionnach/nthlayer-workers/commit/53a075aaa851c3392003520071cf6bf061c64b30))
* take the default model from nthlayer-common, the old one is retired (opensrm-s6f4m) ([884c0d5](https://github.com/rsionnach/nthlayer-workers/commit/884c0d50236b28401f077653c88f791829e02828))

## [9.2.1](https://github.com/rsionnach/nthlayer-workers/compare/v9.2.0...v9.2.1) (2026-12-31)


### Bug Fixes

* find an open case in one read of core [opensrm-si0p1] ([7eb682f](https://github.com/rsionnach/nthlayer-workers/commit/7eb682f98a857e83da0f366817aac58419763188))

## [9.2.0](https://github.com/rsionnach/nthlayer-workers/compare/v9.1.3...v9.2.0) (2026-12-31)


### Features

* nthlayer-learn answers from core (opensrm-8e06) ([6cc97ee](https://github.com/rsionnach/nthlayer-workers/commit/6cc97ee8983e9885f05eddbef8d76a862d5cd176))


### Bug Fixes

* a recommended dependency loads on a v2 manifest (opensrm-tct0) ([aedcfd7](https://github.com/rsionnach/nthlayer-workers/commit/aedcfd750e38f9b02215c15afc2eed35a4d8c980))
* do not write v1-only fields to a v2 manifest (opensrm-setfk) ([eb0996a](https://github.com/rsionnach/nthlayer-workers/commit/eb0996a98397e42bd0c04c6e03259eb3841e7632))
* drift advice names a command that exists (opensrm-dhd5) ([6172fb8](https://github.com/rsionnach/nthlayer-workers/commit/6172fb88e495a0f5fc17b2b6acfc43f61b926574))
* the observe commands say what replaced them (opensrm-dhd5) ([a8140e8](https://github.com/rsionnach/nthlayer-workers/commit/a8140e8dbca87b8e1e32bb0664505556a68aa764))

## [9.1.3](https://github.com/rsionnach/nthlayer-workers/compare/v9.1.2...v9.1.3) (2026-12-31)


### Bug Fixes

* an incident waits for a core that never answers (opensrm-nn18m) ([5496e50](https://github.com/rsionnach/nthlayer-workers/commit/5496e505d9aff76388fb231112c0e1e5e3c23abb))
* one bad snapshot no longer stops retrospectives (opensrm-gvuvo) ([f2e639c](https://github.com/rsionnach/nthlayer-workers/commit/f2e639c07f0f8015f75e8baccd460339d9426902))
* respond keeps a verdict core did not take (opensrm-nn18m) ([754dbd4](https://github.com/rsionnach/nthlayer-workers/commit/754dbd44ef038f30922301802f93a2cff17fabc8))

## [9.1.2](https://github.com/rsionnach/nthlayer-workers/compare/v9.1.1...v9.1.2) (2026-12-30)


### Bug Fixes

* judge contract promises on the SLO's own window (opensrm-rgab5) ([8fad032](https://github.com/rsionnach/nthlayer-workers/commit/8fad0321d0e194c7cb8af4498181aecd3c21e7be))

## [9.1.1](https://github.com/rsionnach/nthlayer-workers/compare/v9.1.0...v9.1.1) (2026-12-30)


### Bug Fixes

* a failed incident names the agents to take over (opensrm-g8eaa) ([30e3ab3](https://github.com/rsionnach/nthlayer-workers/commit/30e3ab3e09bcb22b95eb832698673151653965a0))
* a pruned incident's breach keeps its incident (opensrm-9rij) ([4d9eae4](https://github.com/rsionnach/nthlayer-workers/commit/4d9eae4bd9037e65141580649645a7370006cfce))
* respond's advice for an unstamped approval works (opensrm-qsiy) ([e4e8d2c](https://github.com/rsionnach/nthlayer-workers/commit/e4e8d2c665ef248be76040686d2c1bcc500d1603))


### Documentation

* name the hand-over and pruned triggers plainly (opensrm-a6yta) ([f7e58f1](https://github.com/rsionnach/nthlayer-workers/commit/f7e58f110400bc451bf2191f71a64cd1a961d272))

## [9.1.0](https://github.com/rsionnach/nthlayer-workers/compare/v9.0.0...v9.1.0) (2026-12-29)


### Features

* a change-feed reader that lists, then follows (opensrm-ace3) ([8d2d9cb](https://github.com/rsionnach/nthlayer-workers/commit/8d2d9cbd893240fd3763eb72cc72172be971eebd))
* a module can be woken by a change (opensrm-iibu) ([9535575](https://github.com/rsionnach/nthlayer-workers/commit/9535575022c1ce711fd68a59ea72edb8ff1a1078))
* correlate, respond, learn read the change feed (opensrm-iibu) ([aaddaf0](https://github.com/rsionnach/nthlayer-workers/commit/aaddaf006c3682109cf42a1267b720f0f63dcc07))


### Documentation

* the change feed, and upgrading to 9.1 (opensrm-iibu) ([16b2713](https://github.com/rsionnach/nthlayer-workers/commit/16b27135a311e1d02aa5e358caa6e989229f5eb1))

## [9.0.0](https://github.com/rsionnach/nthlayer-workers/compare/v8.2.0...v9.0.0) (2026-12-28)


### ⚠ BREAKING CHANGES

* needs nthlayer-core 5.3.0 or later. With an older core no module runs. See docs/upgrading-9.0.md.

### Features

* run a module only while holding its lease [opensrm-6aww] ([3eb6de6](https://github.com/rsionnach/nthlayer-workers/commit/3eb6de62edfa370487c048c2ea86984b993b1b48))


### Documentation

* describe the lease in the runner's steps [opensrm-6aww] ([7ba93d6](https://github.com/rsionnach/nthlayer-workers/commit/7ba93d6317b594bf65fd0f28c846ab521b2373c8))

## [8.2.0](https://github.com/rsionnach/nthlayer-workers/compare/v8.1.0...v8.2.0) (2026-12-27)


### Features

* derive worker record ids from their inputs [opensrm-vsgd] ([a922465](https://github.com/rsionnach/nthlayer-workers/commit/a922465e13079c82dc1489df40501b314322b8bc))


### Documentation

* upgrade note and clearer names for derived ids [opensrm-vsgd] ([6475ce1](https://github.com/rsionnach/nthlayer-workers/commit/6475ce1a05a0478fa500baec3f2f00295d27cb2e))

## [8.1.0](https://github.com/rsionnach/nthlayer-workers/compare/v8.0.1...v8.1.0) (2026-12-27)


### Features

* each module runs in its own task; serve --modules · opensrm-xko6 ([8061920](https://github.com/rsionnach/nthlayer-workers/commit/80619209fd6bb73b92d2ea2591da93d205996cf1))


### Documentation

* 8.1 upgrade note and the advisory notes [opensrm-xko6] ([07a9e81](https://github.com/rsionnach/nthlayer-workers/commit/07a9e816e1aaf717fee24815291470b50c3c54d9))

## [8.0.1](https://github.com/rsionnach/nthlayer-workers/compare/v8.0.0...v8.0.1) (2026-12-26)


### Bug Fixes

* an outcome core will not take is final · opensrm-7rrt ([06da7a0](https://github.com/rsionnach/nthlayer-workers/commit/06da7a082f62f2965206a54ea9bd29725df8734e))
* drop notification paths the approval server left · opensrm-rv30 ([9096208](https://github.com/rsionnach/nthlayer-workers/commit/9096208b054f6ceb81f10cf68c7d3e9cf0f8552f))

## [8.0.0](https://github.com/rsionnach/nthlayer-workers/compare/v7.3.0...v8.0.0) (2026-12-25)


### ⚠ BREAKING CHANGES

* an approval without core's recorded_by stamp no longer runs an action, and approved_by is the stamp, not producer.system.
* nthlayer-respond serve and nthlayer_workers.respond.server are removed, with RespondConfig.server_host, server_port and slack_signing_secret. Approve or reject in the Bench instead.

### Features

* count an approval only with core's stamp · opensrm-95ni ([bb244ba](https://github.com/rsionnach/nthlayer-workers/commit/bb244bac9d3092bdc8f0bcb06501f88af78e1c5d))
* remove the legacy respond approval server · opensrm-1knc.1 ([e5b80bc](https://github.com/rsionnach/nthlayer-workers/commit/e5b80bc4063c93b808f9e013b0b033a324815446))

## [7.3.0](https://github.com/rsionnach/nthlayer-workers/compare/v7.2.0...v7.3.0) (2026-12-24)


### Features

* workers check their core token at startup · opensrm-u9wc ([dc2115c](https://github.com/rsionnach/nthlayer-workers/commit/dc2115c1176e41522a128fc2849e577f195066c6))

## [7.2.0](https://github.com/rsionnach/nthlayer-workers/compare/v7.1.0...v7.2.0) (2026-12-24)


### Features

* respond renders snapshot context in prompts · opensrm-tko8.5 ([e5befdc](https://github.com/rsionnach/nthlayer-workers/commit/e5befdc3a00666d9fe9e1fafa557b87118b86da5))

## [7.1.0](https://github.com/rsionnach/nthlayer-workers/compare/v7.0.3...v7.1.0) (2026-12-24)


### Features

* correlate puts manifest context on the snapshot · opensrm-tko8.4 ([0f66ba1](https://github.com/rsionnach/nthlayer-workers/commit/0f66ba1e84e93e7ddc1c383af5d4d5b833da70cd))


### Documentation

* architecture lists the snapshot's context · opensrm-tko8.4 ([f28bec8](https://github.com/rsionnach/nthlayer-workers/commit/f28bec83da7342b83b8f398b960adce0b08577d8))

## [7.0.3](https://github.com/rsionnach/nthlayer-workers/compare/v7.0.2...v7.0.3) (2026-12-24)


### Bug Fixes

* respond opens an infrastructure incident's case late · opensrm-czlx ([d947a13](https://github.com/rsionnach/nthlayer-workers/commit/d947a13bedfcf1a20b320a41134c5c9eaca13e9f))

## [7.0.2](https://github.com/rsionnach/nthlayer-workers/compare/v7.0.1...v7.0.2) (2026-12-24)


### Bug Fixes

* respond drops terminal incidents past retention from memory · opensrm-jpw1 ([314b45a](https://github.com/rsionnach/nthlayer-workers/commit/314b45af526b5d921b60ac9212ef33e74a3965e8))
* standalone respond counts a run done only when verified · opensrm-hhyd ([3de7527](https://github.com/rsionnach/nthlayer-workers/commit/3de7527242bef895fa4e65250f1965a30b6fe081))
* webhook escapes only the verify query; refusals list inputs · opensrm-dkhh ([4f276ab](https://github.com/rsionnach/nthlayer-workers/commit/4f276ab4b7d9e058f9f6ee36f816359b379312bd))

## [7.0.1](https://github.com/rsionnach/nthlayer-workers/compare/v7.0.0...v7.0.1) (2026-12-24)


### Bug Fixes

* gate fetches core's page cap; tidy names · opensrm-bx71 ([55ec17a](https://github.com/rsionnach/nthlayer-workers/commit/55ec17a42c4e6ab27201244c5f57dfe51ae41964))
* name a quarantined module's skip and its remedy · opensrm-zhnd ([dfd32cc](https://github.com/rsionnach/nthlayer-workers/commit/dfd32cc8aaee3dc8270b159350c489e7f9a7ca26))

## [7.0.0](https://github.com/rsionnach/nthlayer-workers/compare/v6.1.0...v7.0.0) (2026-12-23)


### ⚠ BREAKING CHANGES

* with RESPOND_APPROVED_ACTIONS on, an approved webhook action whose verify check fails, returns no data, is not boolean or is missing now escalates instead of resolving; the packaged rollback is a stub. See docs/upgrading-7.0.md.

### Features

* approved actions count only when verified · opensrm-7vt9 ([bf24299](https://github.com/rsionnach/nthlayer-workers/commit/bf242991a782ef6a82433c8486073f21c5805e20))

## [6.1.0](https://github.com/rsionnach/nthlayer-workers/compare/v6.0.0...v6.1.0) (2026-12-22)


### Features

* per-module heartbeat, restore failures, no_data · opensrm-mxb5 ([0ad6c65](https://github.com/rsionnach/nthlayer-workers/commit/0ad6c65e529584a7832bdae0f87eeed46bb3cd8f))

## [6.0.0](https://github.com/rsionnach/nthlayer-workers/compare/v5.7.1...v6.0.0) (2026-12-21)


### ⚠ BREAKING CHANGES

* nthlayer-workers gate exits 1 where it used to approve: no reading, stale readings, unknown or missing tier. See docs/upgrading-6.0.md.

### Features

* deploy gate fails closed · opensrm-uovq (ju45, bc5a) ([a58acce](https://github.com/rsionnach/nthlayer-workers/commit/a58acce425a23082caa0ccfd66c69136c165d19f))


### Code Refactoring

* gate hint above its use, sorted exports · opensrm-uovq ([e0af42f](https://github.com/rsionnach/nthlayer-workers/commit/e0af42fbe2ffc23c51f0d4ea9152f849b480d5fa))


### Documentation

* high-tier row in the 6.0 guide, floor rationale · opensrm-uovq ([eb3394e](https://github.com/rsionnach/nthlayer-workers/commit/eb3394e1097a81d5327902ecc0b8c6f63707e81f))

## [5.7.1](https://github.com/rsionnach/nthlayer-workers/compare/v5.7.0...v5.7.1) (2026-12-20)


### Bug Fixes

* **deps:** release with the nthlayer-common 6.0.0 floor · opensrm-wb6v.7 ([ff80211](https://github.com/rsionnach/nthlayer-workers/commit/ff802112d5181dd9d9d855f5fe61bfa8fc2eafb7))


### Documentation

* fold advisory notes into the floor comment · opensrm-wb6v.7 ([bb8a3be](https://github.com/rsionnach/nthlayer-workers/commit/bb8a3bef95953ed13299db02c020dfa0373851f0))

## [5.7.0](https://github.com/rsionnach/nthlayer-workers/compare/v5.6.1...v5.7.0) (2026-12-19)


### Features

* measure the outcomes judgment SLO · opensrm-vilm ([21ce5c0](https://github.com/rsionnach/nthlayer-workers/commit/21ce5c0e2ef2480cf8e3e42bd703e711855981e8))


### Documentation

* fold advisory notes into the outcomes comments · opensrm-vilm ([183fe4d](https://github.com/rsionnach/nthlayer-workers/commit/183fe4d126c30032cfe86b8c6bd93380e445dc7a))

## [5.6.1](https://github.com/rsionnach/nthlayer-workers/compare/v5.6.0...v5.6.1) (2026-12-18)


### Bug Fixes

* a non-vector budget result is not duplicate series (opensrm-to10) ([7360ffe](https://github.com/rsionnach/nthlayer-workers/commit/7360ffe63f5fa82052f63d5131ee083649a01be6))
* measure worker evaluates judgment SLOs with no query (opensrm-7jzr) ([a0f8dfc](https://github.com/rsionnach/nthlayer-workers/commit/a0f8dfc9929636e46f1717b82d42b22cd60b3e06))
* observe no-reading wording for duplicates and not_evaluable (opensrm-to10) ([0f7db9c](https://github.com/rsionnach/nthlayer-workers/commit/0f7db9c486fac5326ade3bc9d4462430ce6e038f))


### Code Refactoring

* fold in advisory clarity/excellence notes (opensrm-to10) ([c0a7f71](https://github.com/rsionnach/nthlayer-workers/commit/c0a7f71a7ce0d6cd175f95f90f4bce0ef46b8104))


### Documentation

* advisory fixes from the opensrm-7jzr gate ([1f576c9](https://github.com/rsionnach/nthlayer-workers/commit/1f576c90a4a744fc3baa76d91d048aa76bf7cc91))

## [5.6.0](https://github.com/rsionnach/nthlayer-workers/compare/v5.5.1...v5.6.0) (2026-12-17)


### Features

* a no-reading SLO explanation names a next step · opensrm-iwax ([85effca](https://github.com/rsionnach/nthlayer-workers/commit/85effcab54a5b65d9104fff275a51c35bb936aa3))


### Bug Fixes

* decision record says when no budget was read · opensrm-le9v ([cf5c6e2](https://github.com/rsionnach/nthlayer-workers/commit/cf5c6e268555114500f78c336c7ab59ea6d0fb4c))

## [5.5.1](https://github.com/rsionnach/nthlayer-workers/compare/v5.5.0...v5.5.1) (2026-12-17)


### Bug Fixes

* no budget reading is not an SLI of 0% · opensrm-e8sd ([ba18e1a](https://github.com/rsionnach/nthlayer-workers/commit/ba18e1aeec0139b67a5d1635b84b5aae76c083d1))


### Documentation

* fold advisory clarity notes · opensrm-e8sd ([253a190](https://github.com/rsionnach/nthlayer-workers/commit/253a1900e20670c620f31cd14f14fbff62e74a15))

## [5.5.0](https://github.com/rsionnach/nthlayer-workers/compare/v5.4.0...v5.5.0) (2026-12-15)


### Features

* respond reads measure verdicts only in the 5.0 shape (opensrm-dcyy) ([03b634b](https://github.com/rsionnach/nthlayer-workers/commit/03b634b632dabaecdea05215d9b339e49a9a1665))


### Documentation

* advisory clarity fixes from the opensrm-dcyy gate ([873dec3](https://github.com/rsionnach/nthlayer-workers/commit/873dec3f8459678ba9b193b1a60d24fa67468219))

## [5.4.0](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.10...v5.4.0) (2026-12-14)


### Features

* **respond:** act on the Bench's approve or reject · opensrm-zcup ([3de378a](https://github.com/rsionnach/nthlayer-workers/commit/3de378ad666c2cd734ff16cf34734cd0b5007a1a))

## [5.3.10](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.9...v5.3.10) (2026-12-14)


### Bug Fixes

* a failed state fetch defers the module (opensrm-zlkj) ([84e7a8a](https://github.com/rsionnach/nthlayer-workers/commit/84e7a8a8fc1e833d10599288187d6c1bb3b6957a))

## [5.3.9](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.8...v5.3.9) (2026-12-14)


### Bug Fixes

* correlate's event store compares instants (opensrm-ffpk) ([70a5bbd](https://github.com/rsionnach/nthlayer-workers/commit/70a5bbd70c090d71c386d1507341df174627fceb))

## [5.3.8](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.7...v5.3.8) (2026-12-14)


### Bug Fixes

* summary samples and first/last seen order by instant (opensrm-ma17) ([2a28736](https://github.com/rsionnach/nthlayer-workers/commit/2a287365d29558c389451dc10e371160a038646f))

## [5.3.7](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.6...v5.3.7) (2026-12-14)


### Bug Fixes

* all correlate timestamp readers use one parser (opensrm-o7kk) ([e87a67c](https://github.com/rsionnach/nthlayer-workers/commit/e87a67c8b021e2b1f4788138936b74b7e38b7282))

## [5.3.6](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.5...v5.3.6) (2026-12-14)


### Bug Fixes

* measure skips a judgment SLO with no target (opensrm-8wn9) ([4e5a57d](https://github.com/rsionnach/nthlayer-workers/commit/4e5a57d64677a293d94487395493b250d4dad8c1))

## [5.3.5](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.4...v5.3.5) (2026-12-13)


### Bug Fixes

* correlate poll cursor advances by instant (opensrm-4epo) ([f4dadab](https://github.com/rsionnach/nthlayer-workers/commit/f4dadabdf03ab7ea52c83ddfec46c0f600c2bc9c))

## [5.3.4](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.3...v5.3.4) (2026-12-13)


### Bug Fixes

* correlate parses every timestamp one way (opensrm-c6sf) ([f6f7d01](https://github.com/rsionnach/nthlayer-workers/commit/f6f7d01dcede7f90db6f3ac9a772f5dbba07ce23))

## [5.3.3](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.2...v5.3.3) (2026-12-13)


### Bug Fixes

* a breach with no value or target says null, not 0 (opensrm-ttdh) ([722e21b](https://github.com/rsionnach/nthlayer-workers/commit/722e21bd990c84aa2695aeffa9bf6e555d0110a8))

## [5.3.2](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.1...v5.3.2) (2026-12-13)


### Bug Fixes

* every module runs at startup on a just-booted host (opensrm-8in7) ([3f94d69](https://github.com/rsionnach/nthlayer-workers/commit/3f94d694ebc1513dd47cb12b99bc7d36e265619b))
* serve stops within 20s of SIGTERM while core is down (opensrm-c07l) ([91fc03e](https://github.com/rsionnach/nthlayer-workers/commit/91fc03eb12bc5fa2d0220cb8966a8dfff7e6758d))

## [5.3.1](https://github.com/rsionnach/nthlayer-workers/compare/v5.3.0...v5.3.1) (2026-12-12)


### Bug Fixes

* reversal_rate queries common's ratio contract (opensrm-wo62.3) ([b1050af](https://github.com/rsionnach/nthlayer-workers/commit/b1050afee7950199057f1d05aa3f8675a633dc29))
* ship the prompts and safe-action policy in the wheel (opensrm-tpxk) ([4fac85b](https://github.com/rsionnach/nthlayer-workers/commit/4fac85bdd9959553923e1035352f46c1068c3f07))


### Code Refactoring

* learn reads core's derived outcome (opensrm-i0jq) ([b425e28](https://github.com/rsionnach/nthlayer-workers/commit/b425e2864184f22b574955b5831beed86dc1f5f6))


### Documentation

* advisory clarity fold-in from the opensrm-7qwi gate ([0bfd116](https://github.com/rsionnach/nthlayer-workers/commit/0bfd116c319d9d0a4392d87d772cb35181aa332b))
* advisory clarity fold-in from the opensrm-tpxk gate ([973f0da](https://github.com/rsionnach/nthlayer-workers/commit/973f0da2205e17256ba2e31c5a8dcaff74015c08))
* advisory excellence fold-in from the opensrm-7qwi gate ([4b16316](https://github.com/rsionnach/nthlayer-workers/commit/4b1631645cc5e0f9d6815bf1fc0177e5e2e4cff1))
* advisory excellence fold-in from the opensrm-tpxk gate ([c295462](https://github.com/rsionnach/nthlayer-workers/commit/c29546273eb1a02d405d9eb91b4fae9edf90d90e))
* advisory fold-ins for the ratio contract (opensrm-wo62.3) ([fd90d79](https://github.com/rsionnach/nthlayer-workers/commit/fd90d79103c4032e8e885880a1347ee82cb89723))
* advisory fold-ins from the opensrm-i0jq gate ([a2804de](https://github.com/rsionnach/nthlayer-workers/commit/a2804deaa48e2a4245310814aa8864272c57178b))

## [5.3.0](https://github.com/rsionnach/nthlayer-workers/compare/v5.2.0...v5.3.0) (2026-12-10)


### Features

* **correlate:** carry breach details in the snapshot (opensrm-pf17.1) ([c62d4d4](https://github.com/rsionnach/nthlayer-workers/commit/c62d4d4a0f2bac55563416b5297332b78f721366))
* **respond:** show the breached SLO to the agents (opensrm-pf17.1) ([d72ba51](https://github.com/rsionnach/nthlayer-workers/commit/d72ba5171802ccb1fd1c650c3395b5084d16526f))


### Documentation

* **r5:** advisory comment fixes · opensrm-pf17.1 ([fdb2d17](https://github.com/rsionnach/nthlayer-workers/commit/fdb2d178629bf656f3cca18724e1f6297b9a49ff))

## [5.2.0](https://github.com/rsionnach/nthlayer-workers/compare/v5.1.1...v5.2.0) (2026-12-10)


### Features

* **correlate:** attach recent changes to snapshots (opensrm-l6qh.3) ([a9714ab](https://github.com/rsionnach/nthlayer-workers/commit/a9714abca77f088d802e444a63efdfd98b3c5d90))
* **correlate:** rank changes by time before the breach (opensrm-l6qh.3) ([8de574f](https://github.com/rsionnach/nthlayer-workers/commit/8de574f7049b5f6a6fd1ada415e30c693d020457))
* **respond:** show recent changes to the investigation agent (opensrm-l6qh.3) ([720e8a9](https://github.com/rsionnach/nthlayer-workers/commit/720e8a9db73118db6dc6056029906df9f140c611))


### Code Refactoring

* **correlate:** advisory fold-in for change lookup (opensrm-l6qh.3) ([e142861](https://github.com/rsionnach/nthlayer-workers/commit/e14286165c5c9803eec172da18ca83ff5ac87b09))


### Documentation

* deploy and config changes on snapshots (opensrm-l6qh.3) ([3135d85](https://github.com/rsionnach/nthlayer-workers/commit/3135d85ae04198110fc8f7d633d1e3b60972ef69))

## [5.1.1](https://github.com/rsionnach/nthlayer-workers/compare/v5.1.0...v5.1.1) (2026-12-10)


### Bug Fixes

* learn signals an operator override once (opensrm-g6y4) ([10d6041](https://github.com/rsionnach/nthlayer-workers/commit/10d6041ce776e94d2c565c62de060090c4203e02))


### Code Refactoring

* advisory notes from the opensrm-g6y4 gate ([c793252](https://github.com/rsionnach/nthlayer-workers/commit/c793252a8681e8ab46d865cb6f1f0de94cd1cb7a))

## [5.1.0](https://github.com/rsionnach/nthlayer-workers/compare/v5.0.1...v5.1.0) (2026-12-08)


### Features

* autonomy_change names its breaches as causes only (opensrm-hq2z) ([dc74bc1](https://github.com/rsionnach/nthlayer-workers/commit/dc74bc13b4f6eb748c73afef106cf287fac7eb23))


### Documentation

* 6imd and 7pv8 upgrade notes under 5.0 (opensrm-65ts) ([0d83288](https://github.com/rsionnach/nthlayer-workers/commit/0d83288d2167d3481bcd185f1805d800d508a3f9))
* advisory notes from the opensrm-hq2z gate ([01edf3a](https://github.com/rsionnach/nthlayer-workers/commit/01edf3a36607886e878482cbf09c07e70011aeb3))

## [5.0.1](https://github.com/rsionnach/nthlayer-workers/compare/v5.0.0...v5.0.1) (2026-12-08)


### Code Refactoring

* measure reads judgment series names from common (opensrm-l3rp) ([529364d](https://github.com/rsionnach/nthlayer-workers/commit/529364de3c15c2192e0f44d8fbd95732df59e5b2))


### Documentation

* series comment beside its query, names' source (opensrm-l3rp) ([95e2ccf](https://github.com/rsionnach/nthlayer-workers/commit/95e2ccf65b385833603c8dee703b584cf1420d36))

## [5.0.0](https://github.com/rsionnach/nthlayer-workers/compare/v4.5.0...v5.0.0) (2026-12-07)


### ⚠ BREAKING CHANGES

* measure's verdicts no longer carry a top-level data key; readers of data.<key> must read metadata.custom.<key> and subject.summary.

### Features

* learn.outcome reads core oldest first (opensrm-6imd) ([3f21347](https://github.com/rsionnach/nthlayer-workers/commit/3f213470f24c8325c78add37d04272249579654a))
* measure verdicts in the to_dict shape (opensrm-bdpr) ([95e84d7](https://github.com/rsionnach/nthlayer-workers/commit/95e84d7b48879508ddf4d570af84c4dbd594a225))
* thresholds read the A1 §4.5 nthlayer_* series (opensrm-7pv8) ([0c882bc](https://github.com/rsionnach/nthlayer-workers/commit/0c882bcdae0002d2bfddfc8e0346e8de1b153392))


### Documentation

* advisory fixes from the opensrm-bdpr gate ([18bb98e](https://github.com/rsionnach/nthlayer-workers/commit/18bb98ee093675fa16c2ea80b360b752675229ec))
* outcome sweeps need core 4.1.0 (opensrm-6imd) ([272a25e](https://github.com/rsionnach/nthlayer-workers/commit/272a25e4847e33ca852eaf6cde8db40dda6dca79))

## [4.5.0](https://github.com/rsionnach/nthlayer-workers/compare/v4.4.0...v4.5.0) (2026-11-30)


### Features

* operator settings for the autonomy ratchet (opensrm-3g06) ([e71f4ba](https://github.com/rsionnach/nthlayer-workers/commit/e71f4baf579d3799be1a913c2ee69e70bd967ee8))


### Bug Fixes

* learn.outcome reaches expiry, resolves once (opensrm-lpbi) ([9ea6f10](https://github.com/rsionnach/nthlayer-workers/commit/9ea6f103891c4531e5e807830b063d9847c59b6d))
* require nthlayer-common 5.12.4 (opensrm-lpbi) ([ab56867](https://github.com/rsionnach/nthlayer-workers/commit/ab56867fb328dcae14e8c30d25792d95905d173c))
* the runner says when state is not saved or restored (opensrm-youu) ([5ab4128](https://github.com/rsionnach/nthlayer-workers/commit/5ab41286a6775e4c32b6c28d2bea6dc8fe088f3d))


### Documentation

* advisory wording from the gate · opensrm-lpbi ([3b7f01a](https://github.com/rsionnach/nthlayer-workers/commit/3b7f01a6e33c3ce46680d374d2b01d7f855386a5))

## [4.4.0](https://github.com/rsionnach/nthlayer-workers/compare/v4.3.0...v4.4.0) (2026-11-25)


### Features

* observe reads error budgets from generate's rules (opensrm-9qa6) ([a968670](https://github.com/rsionnach/nthlayer-workers/commit/a9686707684543c836894a4317a1b252f0a5408c))
* respond resolves the case of a resolved incident (opensrm-j9io) ([8016033](https://github.com/rsionnach/nthlayer-workers/commit/80160339cd11f76010a256e93daa6fdf24665152))


### Bug Fixes

* observe reads an SLO only when its query is a ratio (opensrm-1jrk) ([1515a49](https://github.com/rsionnach/nthlayer-workers/commit/1515a49f3d2c2d40735d243e551717cf2ad62b81))
* require nthlayer-common 5.12.2 ([b18b729](https://github.com/rsionnach/nthlayer-workers/commit/b18b729b1d20dd8692d4e66e58e1f3742883ac47))
* require nthlayer-common 5.12.2 ([8d984c3](https://github.com/rsionnach/nthlayer-workers/commit/8d984c39d3cc032f729d6d14f7d6445deb231d90))
* retrospectives contain the respond chain (opensrm-91pa) ([dfbdbc0](https://github.com/rsionnach/nthlayer-workers/commit/dfbdbc0ab522e3d98c31b8ccbf20fe1a994b0d9e))


### Documentation

* head the observe upgrade note 4.3.1 (opensrm-1jrk) ([da93eab](https://github.com/rsionnach/nthlayer-workers/commit/da93eabf6f61abe694f2076156a2f259bb19bcac))
* one 4.4 upgrade section for observe (opensrm-9qa6) ([6691ca3](https://github.com/rsionnach/nthlayer-workers/commit/6691ca3a3b06b49dad86d468f4d4ea4f403c5b4c))
* place the respond upgrade note before the observe one (opensrm-j9io) ([b46e537](https://github.com/rsionnach/nthlayer-workers/commit/b46e537c9d87a9daf16023d853c9d45254f48732))
* the retrospective flags in the README synopsis (opensrm-91pa) ([4f6db8b](https://github.com/rsionnach/nthlayer-workers/commit/4f6db8b9e0781be44cd4a55887a92bb69ddb6e69))

## [4.3.0](https://github.com/rsionnach/nthlayer-workers/compare/v4.2.2...v4.3.0) (2026-11-23)


### Features

* one quantity is named reversal rate (opensrm-l0ki) ([6db9545](https://github.com/rsionnach/nthlayer-workers/commit/6db95459090b9013cd74d82d36d5ae37f646b015))


### Bug Fixes

* **measure:** a malformed /manifests entry no longer fails the cycle ([9a5810e](https://github.com/rsionnach/nthlayer-workers/commit/9a5810e7d63fb5c8b1746477139ca2e77da61f1a))
* **measure:** read reversal rate from the A1 nthlayer_* series ([0196af2](https://github.com/rsionnach/nthlayer-workers/commit/0196af25665c2e17ab9176c2698156a392774cf1))
* report a manifest file the scan set aside, on every scan ([0074ad2](https://github.com/rsionnach/nthlayer-workers/commit/0074ad2d10026c80decb52264f7e6503cb8e9a2b))
* require nthlayer-common 5.12.1 ([a90058a](https://github.com/rsionnach/nthlayer-workers/commit/a90058a8e0d7a2e67c6bf5c93130fb7fed4c7c08))


### Documentation

* give the dependency-range rule a home in workers' CLAUDE.md ([5635e07](https://github.com/rsionnach/nthlayer-workers/commit/5635e071dccd931c34d6fc69d42b4a6a3e829d9a))
* head the reversal-rate upgrade note 4.3 ([fc5f735](https://github.com/rsionnach/nthlayer-workers/commit/fc5f7357acb8525d7c8e20d9dfac9add133999ff))

## [4.2.2](https://github.com/rsionnach/nthlayer-workers/compare/v4.2.1...v4.2.2) (2026-11-17)


### Bug Fixes

* **measure:** read the calibrate manifest through common [opensrm-n4v1] ([2fe37fd](https://github.com/rsionnach/nthlayer-workers/commit/2fe37fde1130634740ea3dc9038164b321bebe65))
* **respond:** stamp the incident's service on respond verdicts [opensrm-dm33] ([890be9e](https://github.com/rsionnach/nthlayer-workers/commit/890be9ea70d7e2e601a625ede728c04202bb1c14))

## [4.2.1](https://github.com/rsionnach/nthlayer-workers/compare/v4.2.0...v4.2.1) (2026-11-17)


### Bug Fixes

* **learn:** read a verdict with no outcome as pending, as core does [opensrm-eel4] ([f2b3bb5](https://github.com/rsionnach/nthlayer-workers/commit/f2b3bb5906b60f4a186419d50f7506de861f87b4))
* **respond:** stop POSTing to the retired Arbiter route [opensrm-5d71] ([ad47bbb](https://github.com/rsionnach/nthlayer-workers/commit/ad47bbbe21e8d59cdd4558e22b6a4395c38fe99f))


### Documentation

* **learn:** say what learn reads as pending [opensrm-eel4] ([cb929cc](https://github.com/rsionnach/nthlayer-workers/commit/cb929cceb656837706158fc52239b8bb340ee79e))

## [4.2.0](https://github.com/rsionnach/nthlayer-workers/compare/v4.1.1...v4.2.0) (2026-11-07)


### Features

* **measure:** evaluate every classical SLO from its error budget [opensrm-zo0o]; throughput, freshness, lag and custom SLOs are reported not evaluable. **Requires nthlayer-generate >= 4.1.0 recording rules**: on older rules latency and error_rate SLOs read no data (see docs/upgrading-4.0.md, section 4.2) ([0a4e93e](https://github.com/rsionnach/nthlayer-workers/commit/0a4e93e33c2b7a2794c67ac6330a9d8b95fb719b))


### Bug Fixes


## [4.1.1](https://github.com/rsionnach/nthlayer-workers/compare/v4.1.0...v4.1.1) (2026-11-04)


### Bug Fixes

* require nthlayer-common 5.12.0 ([3509382](https://github.com/rsionnach/nthlayer-workers/commit/3509382636c3951c9ac9f5d9d1c2fed288f3fcb1))

## [4.1.0](https://github.com/rsionnach/nthlayer-workers/compare/v4.0.2...v4.1.0) (2026-11-03)


### Features

* **measure:** emit telemetry as OTel log records [opensrm-quqo]; to export them, set an OTLP gRPC endpoint (see docs/upgrading-4.0.md) ([ddda1e8](https://github.com/rsionnach/nthlayer-workers/commit/ddda1e8dc28874dfd2eac5ce597ce331228d0736))


### Bug Fixes

* require nthlayer-common 5.11.0 ([a0276ad](https://github.com/rsionnach/nthlayer-workers/commit/a0276ad840a0a4ce60da014c885be11d3cbeb6ae))

## [4.0.2](https://github.com/rsionnach/nthlayer-workers/compare/v4.0.1...v4.0.2) (2026-11-02)


### Bug Fixes

* require nthlayer-common 5.10.1 ([5265cfb](https://github.com/rsionnach/nthlayer-workers/commit/5265cfb9d9eba343858ce71f319699d3f79a866e))
* require nthlayer-common 5.10.1 ([a050ee1](https://github.com/rsionnach/nthlayer-workers/commit/a050ee1e14039f85a194370a6ed5b51b08d747a5))

## [4.0.1](https://github.com/rsionnach/nthlayer-workers/compare/v4.0.0...v4.0.1) (2026-11-02)


### Bug Fixes

* **measure:** read the error-budget series generate writes (opensrm-h0at) ([b102aee](https://github.com/rsionnach/nthlayer-workers/commit/b102aee76bfffafa18f4bd43c00cf3477ee9e837))
* **measure:** read the error-budget series generate writes (opensrm-h0at) ([d5fd87d](https://github.com/rsionnach/nthlayer-workers/commit/d5fd87d4a3168f8993ca927afc83ec26261367d4))
* require nthlayer-common 5.10.0 ([1fa7967](https://github.com/rsionnach/nthlayer-workers/commit/1fa7967efc541c5ac8e547b4a0eef4360d8f8d79))
* require nthlayer-common 5.10.0 ([9ad3f0e](https://github.com/rsionnach/nthlayer-workers/commit/9ad3f0e616c777b185cda4688cc8c22dfe1bc609))

## [4.0.0](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.10...v4.0.0) (2026-11-01)


### ⚠ BREAKING CHANGES

* every OTel event the measure module emits is renamed. gen_ai.decision.evaluated becomes one gen_ai.evaluation.result per scored dimension (nthlayer.evaluator.kind=implementation) plus one nthlayer.evaluation.completed summary per evaluation; auto-approved outputs emit the summary only. gen_ai.override.applied becomes a gen_ai.evaluation.result with nthlayer.evaluator.kind=human. gen_ai.calibration.report becomes nthlayer.calibration.report and gen_ai.agent.state.changed becomes nthlayer.autonomy.changed. Attribute keys move to gen_ai.evaluation.*, gen_ai.agent.name and nthlayer.*; see docs/upgrading-4.0.md. LLM-call events now report a derived gen_ai.provider.name instead of "unknown" for bare model names.

### Bug Fixes

* measure telemetry follows OpenSRM Addendum A1 (opensrm-ju8r) ([c195c49](https://github.com/rsionnach/nthlayer-workers/commit/c195c49c43b7521b098190d8e65f1d8d3a5e776b))
* report the LLM provider derived from the model, not "unknown" (opensrm-ju8r) ([7c32022](https://github.com/rsionnach/nthlayer-workers/commit/7c320229e6d26fd35b93a49255886a7ad3f27461))
* workers telemetry uses OpenSRM A1 event names (opensrm-ju8r) ([1fa2edb](https://github.com/rsionnach/nthlayer-workers/commit/1fa2edbb09a59855f26c97c4886e10aca9feba0c))

## [3.0.10](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.9...v3.0.10) (2026-11-01)


### Bug Fixes

* require nthlayer-common 5.9.1 ([b5ba803](https://github.com/rsionnach/nthlayer-workers/commit/b5ba803f9d651deaea1e6d5a2a05ca6a2ff4b55c))
* require nthlayer-common 5.9.1 ([603ba90](https://github.com/rsionnach/nthlayer-workers/commit/603ba9099793e6d43daa0c2ae599608423a1b3ae))

## [3.0.9](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.8...v3.0.9) (2026-11-01)


### Bug Fixes

* require nthlayer-common 5.9.0 ([99f6d3d](https://github.com/rsionnach/nthlayer-workers/commit/99f6d3db79375e57703750c6ddb1ae95ce889da9))
* require nthlayer-common 5.9.0 ([fea595e](https://github.com/rsionnach/nthlayer-workers/commit/fea595e7d0a68ad63bd3ca50580f12d8a3051149))

## [3.0.8](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.7...v3.0.8) (2026-10-31)


### Bug Fixes

* require nthlayer-common 5.8.1 ([b0a9d65](https://github.com/rsionnach/nthlayer-workers/commit/b0a9d65c5e829b9cbb497ab8096070ac1dea4776))
* require nthlayer-common 5.8.1 ([7873180](https://github.com/rsionnach/nthlayer-workers/commit/7873180e5f52616b2a5e8e802af7c009c72500ff))

## [3.0.7](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.6...v3.0.7) (2026-10-31)


### Bug Fixes

* ship the Apache-2.0 LICENSE and declare it in package metadata (opensrm-bqfj) ([aa1aefa](https://github.com/rsionnach/nthlayer-workers/commit/aa1aefa3dfe9d326f5711bdfebcd3032c1621b5f))
* ship the Apache-2.0 LICENSE and declare it in package metadata (opensrm-bqfj) ([b8ca392](https://github.com/rsionnach/nthlayer-workers/commit/b8ca39284abccd8d9d2e5862029e3da090c0f0af))

## [3.0.6](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.5...v3.0.6) (2026-10-29)


### Bug Fixes

* require nthlayer-common 5.8.0 (opensrm-wo62.4.13) ([5b12aba](https://github.com/rsionnach/nthlayer-workers/commit/5b12aba06395e3ca30e56e8789eead903d975670))
* require nthlayer-common 5.8.0 (opensrm-wo62.4.13) ([bda52c3](https://github.com/rsionnach/nthlayer-workers/commit/bda52c37b42dd5a868fdbba98c5a91ebf207a34f))

## [3.0.5](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.4...v3.0.5) (2026-10-28)


### Bug Fixes

* require nthlayer-common 5.6.0 (opensrm-wo62.4.1) ([36dbfc7](https://github.com/rsionnach/nthlayer-workers/commit/36dbfc7a0ad1955ac1e4839d5f36c822074a37c6))
* require nthlayer-common 5.6.0 (opensrm-wo62.4.1) ([3ba6b1c](https://github.com/rsionnach/nthlayer-workers/commit/3ba6b1cb6f4a033cbdaa21770cd965767da17f6b))
* require nthlayer-common 5.7.0 (opensrm-wo62.4.7) ([ddb84a2](https://github.com/rsionnach/nthlayer-workers/commit/ddb84a267237000caa7d47bd651f78542c2dce72))
* require nthlayer-common 5.7.0 (opensrm-wo62.4.7) ([68f9f60](https://github.com/rsionnach/nthlayer-workers/commit/68f9f60a0df9331de040c2fc08d8e67e891f2c69))

## [3.0.4](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.3...v3.0.4) (2026-10-27)


### Dependencies

* require nthlayer-common 5.5.0 (opensrm-wo62.1) ([85feea9](https://github.com/rsionnach/nthlayer-workers/commit/85feea981028961a4957e53884c4f040d8638178))

## [3.0.3](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.2...v3.0.3) (2026-10-24)


### Dependencies

* require nthlayer-common 5.4.0 (opensrm-wo62.1) ([1f0e5c1](https://github.com/rsionnach/nthlayer-workers/commit/1f0e5c1249255688cf3d8e5e14536056bfcd5284))

## [3.0.2](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.1...v3.0.2) (2026-10-23)


### Dependencies

* require nthlayer-common 5.3.1 (opensrm-dww5) ([6a8fa91](https://github.com/rsionnach/nthlayer-workers/commit/6a8fa91ed0f33403da31789404e693430f155b71))

## [3.0.1](https://github.com/rsionnach/nthlayer-workers/compare/v3.0.0...v3.0.1) (2026-10-23)


### Dependencies

* require nthlayer-common 5.3.0 (opensrm-pnmv) ([4ce9308](https://github.com/rsionnach/nthlayer-workers/commit/4ce93088f3405d897595a5090de896e81eaf9f41))

## [3.0.0](https://github.com/rsionnach/nthlayer-workers/compare/v2.0.1...v3.0.0) (2026-10-21)


### ⚠ BREAKING CHANGES

* nthlayer-common 4.0/5.0 moved judgment error magnitudes out of SLOs; a v2 manifest declaring calibration, segments or stability under judgment_slo now fails to load in the CLI path. Declare them under spec.judgment_threshold. See nthlayer-common/docs/upgrading-5.0.md.

### Features

* **measure:** breach summaries print values to 12 significant digits (opensrm-g32d) ([8ee2b57](https://github.com/rsionnach/nthlayer-workers/commit/8ee2b57bc4c97e5202e54d10b7c5f9f2677fd839))
* **measure:** carry threshold state across sibling re-keys; bound the threshold phase (opensrm-g32d) ([7fae68f](https://github.com/rsionnach/nthlayer-workers/commit/7fae68f82a0db8dfc2048bc849c036671505d948))
* **measure:** escape control characters in breach summary segment names (opensrm-g32d) ([5248410](https://github.com/rsionnach/nthlayer-workers/commit/5248410a085ef779de75c712a2544a9709da896b))
* **measure:** evaluate judgment thresholds each cycle (opensrm-g32d) ([3f9d2c2](https://github.com/rsionnach/nthlayer-workers/commit/3f9d2c2ce263d01a3c615e55e744b0e53e579a7b))
* **measure:** harden the threshold sampler's quantile and response handling (opensrm-g32d) ([f2f041c](https://github.com/rsionnach/nthlayer-workers/commit/f2f041ccd893ff1caee072c5361e85f9aad8df39))
* **measure:** keep threshold state for entries that fail to parse; pin assessment re-emission (opensrm-g32d) ([0bba6f8](https://github.com/rsionnach/nthlayer-workers/commit/0bba6f803b7e0fd711a5faf0462b7de8d693371a))
* **measure:** MEASURE_THRESHOLD_AUTONOMY lets threshold breaches reduce autonomy (opensrm-g32d) ([11e2626](https://github.com/rsionnach/nthlayer-workers/commit/11e2626efe819ae1d64d9ea9deec9de7e2c56337))
* **measure:** Prometheus sampler for judgment thresholds (opensrm-g32d) ([75f9532](https://github.com/rsionnach/nthlayer-workers/commit/75f9532fb604e64b990ed1f51fc3df0b4c40494f))
* **measure:** refresh stored threshold identity every cycle; rotate evaluation order (opensrm-g32d) ([d3fb3ee](https://github.com/rsionnach/nthlayer-workers/commit/d3fb3eef860bf8bb211a142b1acadc3e38d1a905))
* **measure:** restored threshold state never raises; reject unknown statuses (opensrm-g32d) ([b5fe1fa](https://github.com/rsionnach/nthlayer-workers/commit/b5fe1fa4e1e59c55a5d7da4f72bec5cb3e529b37))
* **measure:** stable threshold keys, versioned threshold state, readable breach verdicts (opensrm-g32d) ([19aa6c4](https://github.com/rsionnach/nthlayer-workers/commit/19aa6c4f80b893911b92f60dddf5b2e4b9571bf1))
* **measure:** threshold governance holds until re-arm; pin autonomy verdict lineage (opensrm-g32d) ([ba3af4e](https://github.com/rsionnach/nthlayer-workers/commit/ba3af4e62dcd990c8330ca9dd68ebd334d4c8e98))
* **measure:** threshold identity key and duration re-arm state (opensrm-g32d) ([a0f738d](https://github.com/rsionnach/nthlayer-workers/commit/a0f738df3f1873a863cdc860170ee5eba7a833c1))


### Bug Fixes

* **measure:** error magnitudes never reach SLO breach code (opensrm-g32d) ([fddec18](https://github.com/rsionnach/nthlayer-workers/commit/fddec185bf6172ae765cfce878690e008e9c2370))


### Dependencies

* require nthlayer-common 5.2.0 (opensrm-g32d) ([f9c840f](https://github.com/rsionnach/nthlayer-workers/commit/f9c840fc5b6e5d8de42c4e754ce305d4044ebfbc))


### Code Refactoring

* **measure:** label phase 1b and use the threshold severity constant (opensrm-g32d) ([3628352](https://github.com/rsionnach/nthlayer-workers/commit/3628352d0628d46b0722eca52c98d5ea6fa8a018))
* **measure:** name the threshold steps in process_cycle and correct their docs (opensrm-g32d) ([2c8678c](https://github.com/rsionnach/nthlayer-workers/commit/2c8678c3e34f06275cd346c19f76942e6d24f229))


### Documentation

* judgment thresholds, upgrade notes and hard rule 7 (opensrm-g32d) ([53ecc14](https://github.com/rsionnach/nthlayer-workers/commit/53ecc143ae4fc60681becf5b2558b6fa8f7a6a3d))
* **measure:** judgment SLO type counts after decision 3c (opensrm-g32d) ([74a451b](https://github.com/rsionnach/nthlayer-workers/commit/74a451b387a558540595f01d45826f0a7dceaf84))

## [2.0.1](https://github.com/rsionnach/nthlayer-workers/compare/v2.0.0...v2.0.1) (2026-10-06)


### Bug Fixes

* **deps:** admit nthlayer-common 3.0.0, and absorb what it breaks here ([46f769a](https://github.com/rsionnach/nthlayer-workers/commit/46f769a6d452f14f42d569392deac6e012aa2f7e))
* **deps:** admit nthlayer-common 3.0.0, and absorb what it breaks here ([4c4c9a8](https://github.com/rsionnach/nthlayer-workers/commit/4c4c9a8e15f556fd52b5417d012f497f8ebd13ff))


### Code Refactoring

* **tests:** one import path, honest comments, test in the right class ([44c5bb0](https://github.com/rsionnach/nthlayer-workers/commit/44c5bb06bf34a9bb5fa805791baa36c13f470ffb))


### Documentation

* **deps:** label the two breaks instead of numbering them ([1453c1c](https://github.com/rsionnach/nthlayer-workers/commit/1453c1c906a66061154fdd79acdd584cde65c32f))
* **deps:** number the two breaks, and drop a reflow artifact ([c13d743](https://github.com/rsionnach/nthlayer-workers/commit/c13d743b872b165f1b05e34c680d765646606e58))
* **test:** cite the filed follow-up bead, not just the decision ([6585baa](https://github.com/rsionnach/nthlayer-workers/commit/6585baa012afe698fa01e392bdb5c8d4ea161928))
* **test:** stop writing literal counts, and name the guard that exists ([d019813](https://github.com/rsionnach/nthlayer-workers/commit/d019813ae3e97317132c43313b2b7b5c03c0152f))

## [2.0.0](https://github.com/rsionnach/nthlayer-workers/compare/v1.7.1...v2.0.0) (2026-08-28)


### ⚠ BREAKING CHANGES

* **observe:** observe.slo.spec_loader.load_specs now returns LoadedSpecs(service_slos, parse_failures) instead of list[ServiceSLO]. Callers iterating the return value directly must use `.service_slos`. The count exists so a caller can tell a partial view from a complete one: before this, a service whose manifest failed to parse contributed zero SLOs and was indistinguishable from one declaring none. Requires nthlayer-common>=2.1.2.
* **measure:** three public shapes in `measure.adapters.prometheus` changed. `load_specs` now returns `LoadedSpecs(slos, parse_failures)` instead of `list[SLODefinition]` — note the field is `.slos`, NOT `.service_slos` as in observe's separate `LoadedSpecs`; the two are different classes and a migration that assumes one shape will `AttributeError` on the other. `SLODefinition` gains a required `query_kind` field and `EvaluationResult` a required `raw_breach`, so any code constructing either directly now raises `TypeError` until updated. `query_kind` is deliberately defaultless: it selects the breach rule (`judgment_rate` inverts a 0-1 rate to an SLI, `ratio` scales without inverting, `latency_seconds` and `judgment_duration` compare durations, `error_budget` tests a signed budget against zero), and a wrong default would evaluate, write a verdict, and simply be wrong. Also behavioural: judgment hysteresis now counts each window's stored `raw_breach`, so verdicts written by 1.x carry none and stop the count — expect one restarted hysteresis window per judgment SLO on upgrade, rather than a guess at their state. `evaluate-once --hysteresis` below 1 now exits 2. Requires nthlayer-common>=2.1.2.

### Features

* **observe:** return LoadedSpecs from load_specs; require common&gt;=2.1.2 ([dedded3](https://github.com/rsionnach/nthlayer-workers/commit/dedded3fac1fa9475a9ca2b217f5189e3abdf06b))


### Bug Fixes

* **learn:** log and count manifest parse failures in retrospective (opensrm-oh27) ([375f667](https://github.com/rsionnach/nthlayer-workers/commit/375f667ac1469e27261d5572f7edfcb631f46323))
* **learn:** log and count manifest parse failures in retrospective (opensrm-oh27) ([4cee6d7](https://github.com/rsionnach/nthlayer-workers/commit/4cee6d77922f7aed8d9e8f0597c2d0aababae299))
* **measure:** judgment SLO breach check could never fire (opensrm-fxln) ([0da9b39](https://github.com/rsionnach/nthlayer-workers/commit/0da9b39e31ff38346d2a5e1ff0ee2886706d99ea))
* **measure:** load_specs must understand v2 manifests (opensrm-fxln) ([95c63c7](https://github.com/rsionnach/nthlayer-workers/commit/95c63c783b9b07265fc515f2f0ea3e6dcbc241ce))
* **measure:** query and breach rule are a matched pair (opensrm-fxln) ([bbe2c0c](https://github.com/rsionnach/nthlayer-workers/commit/bbe2c0caa826508b9c635915f6a8941651766883))
* **measure:** v2 manifests yielded zero SLOs and judgment SLOs could not breach (opensrm-fxln) ([718c5e6](https://github.com/rsionnach/nthlayer-workers/commit/718c5e6ac16e91fd3a7d3a6e759d713fb0a1814b))
* **observe:** log and count spec parse failures (opensrm-3470) ([5e5769f](https://github.com/rsionnach/nthlayer-workers/commit/5e5769fa77894849077fb48af00bf893a1d19e27))
* **observe:** log and count spec parse failures (opensrm-3470) ([4162edf](https://github.com/rsionnach/nthlayer-workers/commit/4162edf4dc39a9c091baf32645ad871340f41285))


### Code Refactoring

* **learn:** use the shared scan gate instead of a local copy (opensrm-3470) ([5c68d8f](https://github.com/rsionnach/nthlayer-workers/commit/5c68d8fba86f0722a3de61be98be67b096f8f47c))
* **learn:** use the shared scan gate instead of a local copy (opensrm-3470) ([e788c88](https://github.com/rsionnach/nthlayer-workers/commit/e788c88d2f7829eac517e4b0d6e5893a59dfffa1))
* **observe:** extract the parse-failure warning; rename a stale test (opensrm-3470) ([51cc2b2](https://github.com/rsionnach/nthlayer-workers/commit/51cc2b28d21105b58f7b5131d30e9e0572657ee9))
* **observe:** extract the parse-failure warning; rename a stale test (opensrm-3470) ([f320236](https://github.com/rsionnach/nthlayer-workers/commit/f320236a00881898666e78f64217d15c62b43cbe))


### Documentation

* add contributing guide (opensrm-tu04.4) ([866f155](https://github.com/rsionnach/nthlayer-workers/commit/866f155946e22ff198e60d5e0ae78fe74985227e))

## [1.7.1](https://github.com/rsionnach/nthlayer-workers/compare/v1.7.0...v1.7.1) (2026-06-24)


### Documentation

* link to ecosystem testing conventions (opensrm-2wkc) ([f549653](https://github.com/rsionnach/nthlayer-workers/commit/f5496535fda1f216ab6cfbe70d1b46589992b188))
* thin CLAUDE.md; move detail to AGENTS.md + docs/ ([47a3b2f](https://github.com/rsionnach/nthlayer-workers/commit/47a3b2f0ba9c2941fe2c08c1d88ec217999795c2))

## [1.7.0](https://github.com/rsionnach/nthlayer-workers/compare/v1.6.0...v1.7.0) (2026-06-03)


### Features

* **_apply:** apply_recommendations orchestration · opensrm-jmy.6 ([8ece5a3](https://github.com/rsionnach/nthlayer-workers/commit/8ece5a39997a03659d4cceb6d7279b363c5ed05a))
* **_apply:** manifest resolution helper · opensrm-jmy.6 ([9623030](https://github.com/rsionnach/nthlayer-workers/commit/9623030473f4030f6752043c2903678de4d47a9e))
* **_preview:** scalar preview generation · opensrm-jmy.6 ([801a9c5](https://github.com/rsionnach/nthlayer-workers/commit/801a9c5b004694056fdaacbc02eceae626cc9350))
* **_preview:** structural preview + drift marker tests · opensrm-jmy.6 ([4fae732](https://github.com/rsionnach/nthlayer-workers/commit/4fae732d80e205057841a0cee0f5aa8a64eccd37))
* **_yaml:** add apply_at_path with comment preservation · opensrm-jmy.6 ([80ee8b6](https://github.com/rsionnach/nthlayer-workers/commit/80ee8b6e9a9945d95557e616398908b686881c5f))
* **_yaml:** add normalize_scalar for type-tolerant comparison · opensrm-jmy.6 ([3eb0db5](https://github.com/rsionnach/nthlayer-workers/commit/3eb0db5add4ad6a377e95ecfaace486bfcedf39c))
* **_yaml:** add ruamel.yaml round-trip + resolve_path · opensrm-jmy.6 ([fb8cd6b](https://github.com/rsionnach/nthlayer-workers/commit/fb8cd6b9e9afbd22c2748e54c4cc3ff1795dae4e))
* **_yaml:** classify_outcome state machine · opensrm-jmy.6 ([8a8206c](https://github.com/rsionnach/nthlayer-workers/commit/8a8206c3789a533a60bee0f1443cf9cf81d43d16))
* **cli:** wire --pr path with branch + commit + push + gh · opensrm-jmy.6 ([1b43c0c](https://github.com/rsionnach/nthlayer-workers/commit/1b43c0c3387b5ea786897cf1a86ef5993354f9a1))
* **learn:** --include / --exclude flags on recommendations CLI · opensrm-jmy.24 ([baa40dc](https://github.com/rsionnach/nthlayer-workers/commit/baa40dc43142f2e86ac92613c45892f5cb4ab351))
* **learn:** --interactive TUI walkthrough · opensrm-jmy.22 ([024bfe2](https://github.com/rsionnach/nthlayer-workers/commit/024bfe24e6f38f1064ecf593cfae355b9939c20c))
* **learn:** --json output mode for recommendations CLI · opensrm-jmy.25 ([7332662](https://github.com/rsionnach/nthlayer-workers/commit/7332662ea9bb0ae580be8ed414aa255bf445f4aa))
* **learn:** add _gh.py pre-flight checks for jmy.6 (Task E1) ([ede132f](https://github.com/rsionnach/nthlayer-workers/commit/ede132f8326303bf1a1ea8e2f2e06a4d848fe0aa))
* **learn:** add create_pr_via_gh to _gh.py (jmy.6 E2) ([2b49def](https://github.com/rsionnach/nthlayer-workers/commit/2b49defbdc38a1acdde1357946aec7cfb65920bf))
* **learn:** add format_summary to _apply.py (jmy.6 D4) ([da915b8](https://github.com/rsionnach/nthlayer-workers/commit/da915b8a2724731b8f053ec3f3b021060d288343))
* **learn:** add recommendations subcommand + flag validation (jmy.6 F1) ([a80fc02](https://github.com/rsionnach/nthlayer-workers/commit/a80fc02f41bdba504522b6a7e37c721c3351821d))
* **learn:** add_dependency recommendation type · opensrm-jmy.21 ([4e36dd4](https://github.com/rsionnach/nthlayer-workers/commit/4e36dd4ca277178c707fa950dd12a7e3ad2c854d))
* **learn:** financial_impact on SpecRecommendation metadata · opensrm-jmy.23 ([c60ac17](https://github.com/rsionnach/nthlayer-workers/commit/c60ac17f41d537ed72ed2ed7f1ea51fd3692506e))
* **learn:** populate trigger_service on retrospective verdicts ([423ab36](https://github.com/rsionnach/nthlayer-workers/commit/423ab36ee40f4549e9a73ec823186def526ecfb3))
* **learn:** populate trigger_service on worker-path retrospectives ([5d764d6](https://github.com/rsionnach/nthlayer-workers/commit/5d764d6486150ed5ea129af57e325c1b1ad1cc3c))
* **learn:** resolve_trigger_service precedence helper ([4fc8ff3](https://github.com/rsionnach/nthlayer-workers/commit/4fc8ff318e3c89e7baca5de7cba81771a526c5e0))
* **learn:** wire _cmd_recommendations dispatch — F2 (jmy.6) ([f157362](https://github.com/rsionnach/nthlayer-workers/commit/f157362df47638e5ebac5d72571a95780fad390b))
* **recommendations:** add deterministic id field · opensrm-jmy.6 ([e0435cf](https://github.com/rsionnach/nthlayer-workers/commit/e0435cf5f984bb10f850f7f3f6b11e418db05982))
* **recommendations:** add OutcomeKind enum · opensrm-jmy.6 ([f725752](https://github.com/rsionnach/nthlayer-workers/commit/f725752a0e815553940dc83692b1d24d1b04b2ef))
* **recommendations:** add parse_plan_file for --from input · opensrm-jmy.6 ([ce03c53](https://github.com/rsionnach/nthlayer-workers/commit/ce03c53981f8f88817750af20d5b033194322a9a))
* **recommendations:** rename plan artefact to RecommendationPlan · opensrm-jmy.6 ([e8dd8f9](https://github.com/rsionnach/nthlayer-workers/commit/e8dd8f961d159ecd42bf96bc021e3d01bd740984))


### Bug Fixes

* **ci:** add tag-push + workflow_dispatch triggers to release.yml ([d65e97a](https://github.com/rsionnach/nthlayer-workers/commit/d65e97abd16028b3e593d1a4f652ed3bf220806b))
* **ci:** skip __main__ modules in smoke walker; move to release-smoke ([fc499e0](https://github.com/rsionnach/nthlayer-workers/commit/fc499e0172fd6110eb2a54794144ca9c96460a4c))
* guard worker __main__ entry points with if __name__ check ([b1f03ce](https://github.com/rsionnach/nthlayer-workers/commit/b1f03ce028bbe26fd185f252aeee6dcb91cd0b3d))
* **learn:** route ALREADY_APPLIED to skipped + idempotent exit_code · opensrm-1mja ([5248d6e](https://github.com/rsionnach/nthlayer-workers/commit/5248d6e91621f85c84d1992b228a01ad8889dbdd))
* **smoke:** skip legacy measure.api.server (no fastapi dep) ([bcfdbd2](https://github.com/rsionnach/nthlayer-workers/commit/bcfdbd2b2acdfe9781b9ec15e8bd433746f3edff))


### Code Refactoring

* read version from importlib.metadata, not source literal ([7df518f](https://github.com/rsionnach/nthlayer-workers/commit/7df518f83ac8e6f7b2f9929682a35413f3bf59f8))


### Documentation

* **CLAUDE.md:** document release-please + smoke gate + Dependabot ([c6bc45f](https://github.com/rsionnach/nthlayer-workers/commit/c6bc45ff3ac64a8513bf8620f0b6407e26a53fae))

## [1.6.0](https://github.com/rsionnach/nthlayer-workers/compare/v1.5.0...v1.6.0) (2026-05-10)


### Features

* **correlate:** add confidence field to SnapshotSummary (P3-D.3) ([25a3481](https://github.com/rsionnach/nthlayer-workers/commit/25a348110a7d09d9cc785f5289665562b4af38db))
* **correlate:** migrate cold-path CLI from pseudo-verdicts to assessments (opensrm-saun.1.2.1) ([14a46a7](https://github.com/rsionnach/nthlayer-workers/commit/14a46a77dd05436d19b539a18241fe1ad442b099))
* **correlate:** verdict chain correlation analyzer (opensrm-jmy.3) ([5b2a5df](https://github.com/rsionnach/nthlayer-workers/commit/5b2a5df445453ad847428a302b50b6d9c448ca7c))
* **explain:** enrich budget causes with drift assessment data ([57a767d](https://github.com/rsionnach/nthlayer-workers/commit/57a767d7c96d988fa89de1e59d3b6e8249143519))
* **learn:** SpecRecommendation engine — Learn → Spec MVP (opensrm-jmy.2) ([c6f0d94](https://github.com/rsionnach/nthlayer-workers/commit/c6f0d94d8f2bd59bff41831406025ca7c44cd248))
* **learn:** wire spec § 1 financial impact into retrospectives (opensrm-jmy.1) ([2e3312d](https://github.com/rsionnach/nthlayer-workers/commit/2e3312db32e121c19b50253bde2ca7c182bd570b))
* **respond:** eager case creation + saun.1.2 cleanup ([0aede6e](https://github.com/rsionnach/nthlayer-workers/commit/0aede6e407299e96ec03fd4abcf5844f1df196b4))
* **respond:** Instructor-backed structured agent calls (P3-E.2) ([0a52c11](https://github.com/rsionnach/nthlayer-workers/commit/0a52c116a69fca8f8648a034a6779f22b62203b8))
* **respond:** Slack threading + backend-failure isolation (P3-E.4) ([3fe0b4a](https://github.com/rsionnach/nthlayer-workers/commit/3fe0b4a9d8e1c1489c59958a5408637664f92b62))
* **workers:** saun.1.2 wire-format alignment across all worker modules ([f998699](https://github.com/rsionnach/nthlayer-workers/commit/f998699e2319fbfc20af975bae7a7e67553cddaf))


### Bug Fixes

* **respond/remediation:** None-registry safety guard (opensrm-saun.1.3) ([9e770a2](https://github.com/rsionnach/nthlayer-workers/commit/9e770a280174fa8993a0f8c245cff40057785168))
* **respond:** emit OTel event on structured-call failure (R5 follow-up) ([2f436c5](https://github.com/rsionnach/nthlayer-workers/commit/2f436c5e9fe21bc9107e6f1f3fbbad85f7b4c332))
* **respond:** replace stale ../nthlayer-correlate path in error message ([69221da](https://github.com/rsionnach/nthlayer-workers/commit/69221da27e30f5de53d0c766a9bad995820aee3c))
* **respond:** set verdict_type on emitted verdicts (opensrm-saun.1.2) ([8d53e13](https://github.com/rsionnach/nthlayer-workers/commit/8d53e130c504566b0f7257f39d402335364e42f1))
* **safe-actions:** SSRF allowlist, injection guard, response opacity ([cd4330b](https://github.com/rsionnach/nthlayer-workers/commit/cd4330bda77d94b7090c589b7d91d1d468d83911))
* **workers:** handle None from get_sli_value as no-data ([7bbcad8](https://github.com/rsionnach/nthlayer-workers/commit/7bbcad8b02646fa067bb9e839c5191f8a1b62f3f))


### Code Refactoring

* **measure:** adopt 0-100 percentage canonical convention ([713faeb](https://github.com/rsionnach/nthlayer-workers/commit/713faeb45fe0d0509e9c390c8f9676d694825418))


### Documentation

* add README — Tier 2 consolidated worker runtime overview ([548355f](https://github.com/rsionnach/nthlayer-workers/commit/548355fbfcfef66d4289638b8f7455d33aa59c01))
* **CLAUDE.md:** catalogue retrospective financial impact wiring (opensrm-jmy.1) ([a1f0a28](https://github.com/rsionnach/nthlayer-workers/commit/a1f0a28e0e8ee030d56d255e1cc79e119c27104a))
* **CLAUDE.md:** document drift-enriched ExplanationEngine ([0cd1ee2](https://github.com/rsionnach/nthlayer-workers/commit/0cd1ee26dbb77c70ee07a207a43e7509b4352641))
* **CLAUDE.md:** document Instructor-backed agent structure ([ade2f46](https://github.com/rsionnach/nthlayer-workers/commit/ade2f461f1e1894e8d72d1bd083a0e0f8fdcdca8))
* **CLAUDE.md:** document opensrm-5fff.1 percentage convention in measure entries ([3be5fcc](https://github.com/rsionnach/nthlayer-workers/commit/3be5fcc0455b2ab8b351ffb36e499be278baf5f1))
* **CLAUDE.md:** document Slack threading + _safe_send dispatcher wrapper ([4f72d5c](https://github.com/rsionnach/nthlayer-workers/commit/4f72d5c87685dbd1fd8f3382d700b01a37e43e66))
* **CLAUDE.md:** document SnapshotSummary confidence field + tests ([a214c47](https://github.com/rsionnach/nthlayer-workers/commit/a214c47d4ba02efc53dba6aaee786ef7d2556bdd))
* **CLAUDE.md:** document SpecRecommendation engine + RM.7 import fix ([052a64e](https://github.com/rsionnach/nthlayer-workers/commit/052a64e8721c142fe321953d8c989f85586243f8))
* **CLAUDE.md:** document st4s.5 on-call test coverage ([c63fef7](https://github.com/rsionnach/nthlayer-workers/commit/c63fef7628946c195b931f798824ff03d25dc79c))
* **CLAUDE.md:** document test_collect_none_sli_yields_no_data ([a98f07b](https://github.com/rsionnach/nthlayer-workers/commit/a98f07ba909c3667409904197ab1bbd5f75e7091))
* **CLAUDE.md:** expand test_explanation.py inventory entry ([8231265](https://github.com/rsionnach/nthlayer-workers/commit/82312657dbcab16f6bfecdb882635b42028f9565))
* **comments:** inline pointers to saun.1.2 decision corpus ([6370bcd](https://github.com/rsionnach/nthlayer-workers/commit/6370bcdf23fdf40b3737a2fac79abd7754779cbf))

## v1.5.0 — 2026-05-03

First lockstep release with the rest of the v1.5 ecosystem. Phase 5
landed several substantive changes:

**Envelope transport on all 14 submission sites** (opensrm-saun.1.2).
Workers now wrap every verdict and assessment in a CloudEvents v1.0
envelope before submitting to core. Previously workers built envelopes
but stripped them at the wire — a half-implementation discovered by the
saun.1 three-tier integration test. Affected sites: respond ×3, measure
×3, observe ×4, correlate ×3, learn ×2, observe-gate CLI ×1 (note:
respond/verdict_submission removed the dead-code envelope strip).

**`verdict_type` typed column populated at 7 verdict_create sites**
(opensrm-saun.1.2). The Verdict dataclass's `verdict_type` column was
nullable and unset by every emitter; core's `GET /verdicts?type=...`
filter therefore couldn't find verdicts by their domain type. Fix routes
the role label through `verdict_type` at emission time. respond agents
emit `triage` / `investigation` / `communication` / `remediation` per
role; respond's coordinator approve+deny paths emit `remediation` (v1.5
owns the bundled flow; RBAC §10's separate approval/denial typing is a
v2 concept). measure/cli emits `quality_breach` on breach;
measure/tiering/promotion emits `autonomy_change`; bench's
reasoning_capture emits `operator_note`.

**Eager case creation in respond worker** (opensrm-saun.1.2). When respond
opens an `IncidentContext` (from a snapshot or fallback breach), it now
POSTs a case to core concurrently with the incident-open transition,
before triage runs. Operators see incidents in the bench queue
immediately. Case fields: `kind="incident"`, `underlying_verdict` anchored
on the breach verdict (snapshot path: from `data.parent_ids`; fallback
path: `breach["id"]`), `service`, `blast_radius` (env string for core's
`_derive_priority`), `has_active_incident=True`, `briefing` composed from
breach data. Failure non-fatal — case-create errors are logged but the
incident still progresses through the agent pipeline. correlate also
now sets `snapshot_data["parent_ids"]` to the list of QUALITY_SCORE event
verdict ids so respond can read them for the case anchor.

**RemediationAgent hardening against None safe_action_registry**
(opensrm-saun.1.3). Worker mode constructs `RemediationAgent` with
`safe_action_registry=None` (P3-E.3 wires the real registry). Pre-fix,
`parse_response` raised `AttributeError: 'NoneType' object has no attribute
'get'` on every cycle when the canned LLM stub proposed a real action.
Caught by the broad except in `AgentBase.execute`, but every remediation
hit the degraded path. Fix: constructor now accepts `SafeActionRegistry
| None`; when None, `parse_response` logs a warning, forces
`requires_human_approval=True`, and preserves the model's proposal for the
operator to review. `_post_execute` gains a defensive `is not None` guard
on the auto-execute branch.

**Cold-path correlation pseudo-verdicts migrated to assessments**
(opensrm-saun.1.2.1). Six call sites in `correlate/snapshot/model.py`
(×4), `correlate/cli.py`, and `respond/cli.py` were emitting
`verdict_create()` with `subject.type="correlation"` — but
`correlation_snapshot` is in `ASSESSMENT_KINDS`, not `VALID_VERDICT_TYPES`.
The hot-path correlate worker already emitted these correctly as
assessments; this bead aligned the cold-path CLI sites with the same
primitive. `ModelInterface.interpret()` returns `list[Assessment]`
(typed); `correlate_command` writes via `SQLiteAssessmentStore` (sharing
the verdict store's db file). Decision-record write integration deferred
— no `write_decision_assessment` helper exists yet in
`nthlayer-common.records`. Decision-record + Slack notification paths
in `correlate/cli.py` are routed to no-ops with anchoring comments
explaining the maintenance-mode posture.

## Provenance

`nthlayer-workers` is the Tier 2 (background computation) process in the three-tier
NthLayer architecture decided 2026-04-21
([`docs/superpowers/specs/2026-04-21-spec-revision-summary.md`][spec-revision] in the
`opensrm` repo). It is one of the three new repositories created as part of the
six-repo consolidation
([`docs/superpowers/specs/2026-04-21-repo-consolidation-recommendation.md`][consol]).

This single process houses the five worker modules that were previously developed
in five separate repos (`nthlayer-observe`, `nthlayer-measure`, `nthlayer-correlate`,
`nthlayer-respond`, `nthlayer-learn`). Those legacy repos are being deprecated
in favour of this consolidated tree. Forward-port verification was completed
before deprecation
(see `opensrm` repo for the audit record).

Communicates with `nthlayer-core` exclusively via HTTP API — never reads or
writes core's SQLite stores directly. This is the v1.5 boundary that makes
the three-tier model honest.

## Build sequence (epic-level)

The contents of this initial commit reflect work from the **v1.5 epic plan**
([`docs/superpowers/plans/2026-04-21-nthlayer-v1.5-epic-tree.md`][v15-plan]),
phase 3 in particular:

### Phase 3A — module runner

`runner.py` defines the `WorkerModule` protocol (`name`, `restore_state`,
`process_cycle`, `get_state`) and `ModuleRunner` orchestrator. State is
restored from core via `CoreAPIClient.get_component_state(name)` on startup
and persisted via `put_component_state` after each cycle. Heartbeats emit
once per tick where any module ran. Graceful SIGTERM/SIGINT shutdown
finishes the current cycle, persists state, and exits.

### Phase 3B — observe module

Three `WorkerModule` implementations split by cadence:

- `ObserveCollectModule` (60s): polls manifests from core, queries Prometheus
  for SLO indicators, submits `slo_status` assessments + a `portfolio_status`
  rollup with `parent_ids` referencing the contributing slo_status assessment IDs.
- `ObserveDriftModule` (1800s): drift analysis per (service, tier, slo_name,
  window) — emits `drift_signal` assessments.
- `ObserveTopologyModule` (86400s): dependency discovery + per-service blast
  radius calculation — emits `dependency_graph` assessments.

CLI side: `nthlayer-observe` retains 10 commands (collect, drift, verify,
discover, dependencies, blast-radius, portfolio, scorecard, check-deploy,
explain) for local dev use. `nthlayer-workers gate` is the CLI deploy gate
(no HTTP API in v1.5).

### Phase 3C — measure module

`MeasureModule` (60s) — judgment SLO evaluation. Fetches manifests from core,
queries Prometheus per judgment SLO, submits `judgment_slo_evaluation` assessments,
detects HEALTHY→BREACH transitions, emits `quality_breach` verdicts with
severity (low/high/critical) and `autonomy_change` verdicts when governance
reduces autonomy. Five autonomy levels with severity-based reduction rules.

`pipeline/evaluator.py` implements `ModelEvaluator` — Instructor-backed
LLM evaluator for agent output quality scoring. Cost-accounting OTel events.

### Phase 3D — correlate module

Three `WorkerModule` implementations split by responsibility:

- `CorrelateSessionModule` (10s): session-window-based event correlation. Polls
  verdicts/assessments from core, ingests into `SessionWindowManager`, emits
  `correlation_snapshot` assessments on window close (gap=60s, max_duration=15m,
  or `quality_breach` trigger). NL summary via Instructor (5s timeout, non-blocking).
- `CorrelateTopologyModule` (1h): topology drift detection from trace evidence
  vs declared dependencies. Emits `topology_drift` assessments.
- `CorrelateContractModule` (1h): contract divergence — promised vs observed
  availability/latency per service. Emits `contract_divergence` assessments.

### Phase 3E — respond module

`RespondModule` (30s) — incident response coordinator as a worker module.
Polls `correlation_snapshot` assessments (primary) and `quality_breach`
verdicts (fallback after threshold) from core. Drives incidents through the
4-step pipeline (triage → investigation+communication → remediation →
resolution-communication). Submits all verdicts to core via
`CoreAPIClient.submit_verdict()` with CloudEvents envelope. Persists incident
state to `component_state("respond")`. Per-step timeout (90s default) prevents
single-incident lockup. Capture-at-write-time escalation flag.

Design principles documented in
`opensrm/docs/superpowers/specs/2026-04-25-p3-e1-respond-coordinator-worker-design.md`:

- **Situation-shaped triggers, not signal-shaped** — primary trigger is
  `correlation_snapshot` (the situation), fallback to `quality_breach`
  (the signal) only when correlate is degraded.
- **Capture-at-write-time** — store decision-relevant fields on local
  in-process state when the agent has them, instead of re-fetching later.
- **Worker-mode invariant: validate state on entry** — polling-driven entry
  points lack the state-knowledge that operator-driven CLI invocation has.

R5 review (Correctness / Clarity / Edge Cases / Excellence) all PASS.

### Phase 3F — learn module

Two `WorkerModule` implementations:

- `LearnOutcomeModule` (60s): outcome resolution for pending verdicts via
  five paths (lineage / calibration sampling / downstream signal / score-outcome
  divergence / expiry). Emits `calibration_signal` assessments on resolution.
- `LearnRetrospectiveModule` (30s): cursor-based polling for new
  `correlation_snapshot` assessments; wraps existing `build_retrospective`
  to submit `retrospective` assessments (with outcome_coverage transparency).

### Code quality

All Phase 3 modules went through Rule of Five code review (Correctness,
Clarity, Edge Cases, Excellence). The most recent — P3-E.1 (respond) —
captured the discipline as a project convention; that R5 history is in
the relevant per-component review records in the `opensrm` Dolt DB.

## What is in this initial commit

- `src/nthlayer_workers/cli.py` — `nthlayer-workers serve` (registers all
  worker modules with their cadences) and `nthlayer-workers gate` (CLI-only
  deploy gate).
- `src/nthlayer_workers/runner.py` — `ModuleRunner` + `WorkerModule` protocol.
- `src/nthlayer_workers/{observe,measure,correlate,respond,learn}/` — five
  worker module trees.
- `tests/` — comprehensive test coverage per phase, plus integration tests
  for cross-module flows.

## Things deliberately NOT yet in this repo

- **Instructor-backed agent calls in respond.** P3-E.1 ships the structural
  migration (worker module shape, core-API verdict submission, component_state
  persistence). P3-E.2 swaps `llm_call` to `structured_call` with Instructor
  Pydantic models. Tracked as follow-up beads in the epic.
- **Safe-action execution in respond worker mode.** Legacy CLI path retains
  it; worker-mode AWAITING_APPROVAL incidents wait for P3-E.3 approval-verdict
  polling.
- **Notification backends + on-call escalation in respond worker mode.** P3-E.4
  and P3-E.5.
- **Cases API integration for incidents.** Currently respond uses a
  `component_state` blob for active incidents. Cases-API integration is a
  follow-up that brings queryability, lease ownership, and bench integration.
- **SRE operator commands** (oncall, brief, shift-report, suppress,
  post-incident, delegate). These are in the legacy `nthlayer-respond` repo
  on `feat/opensrm-0rg-cli` and are intentionally NOT ported here — they are
  operator-interactive commands that belong in `nthlayer-bench` (Tier 3).
  Inventory + bench-equivalent shape:
  `opensrm/docs/superpowers/specs/2026-04-26-respond-sre-cli-inventory-for-bench.md`.

## How this repo evolves

The five worker modules will continue to evolve in parallel. Major future work:

- **P3-E.2 / E.3 / E.4 / E.5** — respond agent Instructor migration,
  safe-action execution, notification backends, on-call escalation in worker mode.
- **P3-D.3** — correlate NL summaries (already implemented; future iterations
  on prompt design).
- **v1.5 → v2** — migration to IPLD CIDs, Bytewax dataflow option, authorise/
  executor moving into core. Will be developed on a feature branch.

[spec-revision]: ../opensrm/docs/superpowers/specs/2026-04-21-spec-revision-summary.md
[consol]: ../opensrm/docs/superpowers/specs/2026-04-21-repo-consolidation-recommendation.md
[v15-plan]: ../opensrm/docs/superpowers/plans/2026-04-21-nthlayer-v1.5-epic-tree.md
