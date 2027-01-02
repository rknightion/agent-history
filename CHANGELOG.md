# Changelog

## [0.37.4](https://github.com/rknightion/agent-history/compare/v0.37.3...v0.37.4) (2027-01-02)


### Documentation

* refresh documentation for changes since v0.37.2 ([#665](https://github.com/rknightion/agent-history/issues/665)) ([7e27c49](https://github.com/rknightion/agent-history/commit/7e27c49b32029b0aa32e4c80abc6a776c9344e8a))

## [0.37.3](https://github.com/rknightion/agent-history/compare/v0.37.2...v0.37.3) (2027-01-02)


### Bug Fixes

* **catalogue:** credit commits only to pull requests the session worked on ([#663](https://github.com/rknightion/agent-history/issues/663)) ([633c987](https://github.com/rknightion/agent-history/commit/633c98731397f0c4a9040fe627f0699dd536b451))
* **cli:** report why a periodic worker fails or stops ([#662](https://github.com/rknightion/agent-history/issues/662)) ([b6a58f7](https://github.com/rknightion/agent-history/commit/b6a58f7b39697b5e26af418f8bce73156a9cac8d))
* **outcomes:** order watch receipts by when their command finished ([#661](https://github.com/rknightion/agent-history/issues/661)) ([c2a1ea5](https://github.com/rknightion/agent-history/commit/c2a1ea508bfcac36dc2c9244806e3b33ffcc51fe))

## [0.37.2](https://github.com/rknightion/agent-history/compare/v0.37.1...v0.37.2) (2027-01-02)


### Bug Fixes

* **cli:** give mcp the --dsn it is given ([#660](https://github.com/rknightion/agent-history/issues/660)) ([afb54bb](https://github.com/rknightion/agent-history/commit/afb54bb1c280243d4060e88e7331ff84de905e1f))
* **cli:** never read a second config file for the writer DSN ([#647](https://github.com/rknightion/agent-history/issues/647)) ([dcfde72](https://github.com/rknightion/agent-history/commit/dcfde72df42d29a98ffd16645797463db4237c24))
* **cli:** refuse csv and expanded in the direct readers ([#657](https://github.com/rknightion/agent-history/issues/657)) ([fbefa38](https://github.com/rknightion/agent-history/commit/fbefa38829ba440808d0706e1691c39ffa7bb61c))
* **cli:** refuse index scope flags that would be dropped ([#655](https://github.com/rknightion/agent-history/issues/655)) ([3dc723b](https://github.com/rknightion/agent-history/commit/3dc723b79b7c962861065c11460988d017d843af))
* **collect:** report config errors and exit 2 from the standalone collector ([#649](https://github.com/rknightion/agent-history/issues/649)) ([6268754](https://github.com/rknightion/agent-history/commit/6268754c61c184351bc87da5e217161de592a61f))
* **loader:** resolve pi lineage only for the families of changed sessions ([#659](https://github.com/rknightion/agent-history/issues/659)) ([ce2d6ec](https://github.com/rknightion/agent-history/commit/ce2d6ecdabb89c6298e058feb0ec64288b531a9c))
* **loops:** keep pi state logs that carry a review verdict ([#653](https://github.com/rknightion/agent-history/issues/653)) ([f507fdd](https://github.com/rknightion/agent-history/commit/f507fdd8eae408e68582da0443a0665084365e4f))
* **loops:** search unlinked Orca workers only when their evidence changes ([#650](https://github.com/rknightion/agent-history/issues/650)) ([ab00786](https://github.com/rknightion/agent-history/commit/ab007868b5dd989924b96ce7bec990dc7f47b0ce))
* **mcp:** filter the loops tool by context in SQL ([#656](https://github.com/rknightion/agent-history/issues/656)) ([917bac4](https://github.com/rknightion/agent-history/commit/917bac41fce7a75eb87ac13001ed52a4d6459816))
* **mcp:** filter the touched and why tools by context in SQL ([#658](https://github.com/rknightion/agent-history/issues/658)) ([e242d64](https://github.com/rknightion/agent-history/commit/e242d64c0bee8c671296ff9787b459c657e4dfe9))
* **parser:** recognise host-row and review-mode records ([#645](https://github.com/rknightion/agent-history/issues/645)) ([9f90080](https://github.com/rknightion/agent-history/commit/9f90080c1765896a0b1f394116200dfebcfe88d3))


### Performance Improvements

* **catalogue:** compute recent loop totals only for the listed loops ([#648](https://github.com/rknightion/agent-history/issues/648)) ([93c10da](https://github.com/rknightion/agent-history/commit/93c10daa807a740a31bb80a596d9529715bfbe0f))
* **catalogue:** read the stored cost of active sessions ([#651](https://github.com/rknightion/agent-history/issues/651)) ([ba34c5c](https://github.com/rknightion/agent-history/commit/ba34c5ce7c254c03cae547aa5b4600adbbd1e386))


### Documentation

* refresh documentation for changes since 9f90080c1765 ([#654](https://github.com/rknightion/agent-history/issues/654)) ([1c2ae96](https://github.com/rknightion/agent-history/commit/1c2ae96b9540a317bc6be9c0b5b7e511c9797611))

## [0.37.1](https://github.com/rknightion/agent-history/compare/v0.37.0...v0.37.1) (2027-01-02)


### Bug Fixes

* **antigravity:** flag step_gap only when two or more steps are missing ([#633](https://github.com/rknightion/agent-history/issues/633)) ([8904634](https://github.com/rknightion/agent-history/commit/8904634afe55f5d31a63a4ed735d60d0550ffb59))
* **metrics:** label the Fireworks Nexus Auto router model ([#637](https://github.com/rknightion/agent-history/issues/637)) ([2a6f9e4](https://github.com/rknightion/agent-history/commit/2a6f9e41d8e17ea5fe264befaef0d83166ba8e09))
* **pricing:** price and label two Fireworks model ids ([#641](https://github.com/rknightion/agent-history/issues/641)) ([73f5d4e](https://github.com/rknightion/agent-history/commit/73f5d4e87ceb0399d8a0ce571650c9ffcfcbf119))


### Documentation

* add LOOP.md with guarded-paths list ([#628](https://github.com/rknightion/agent-history/issues/628)) ([4c90890](https://github.com/rknightion/agent-history/commit/4c90890a3fecbea3ce99df33c905da737f51a7ef))
* refresh documentation for changes since 75606a1f2d03 ([#638](https://github.com/rknightion/agent-history/issues/638)) ([28d9a0e](https://github.com/rknightion/agent-history/commit/28d9a0e1b156f6873604e7b0f1b5659450d1fddb))
* refresh documentation for changes since v0.37.0 ([#634](https://github.com/rknightion/agent-history/issues/634)) ([75606a1](https://github.com/rknightion/agent-history/commit/75606a1f2d03554b607ef0a526c5ff35a2689b5d))

## [0.37.0](https://github.com/rknightion/agent-history/compare/v0.36.0...v0.37.0) (2026-12-30)


### Features

* **analytics:** add weekly prompt cache share and low-reuse session reporting ([#621](https://github.com/rknightion/agent-history/issues/621)) ([691276e](https://github.com/rknightion/agent-history/commit/691276e1362172b6d0768ed974799304dfaf9e57))
* **loops:** accept protocol v5.6 in run-folder reader and efficiency parser ([#624](https://github.com/rknightion/agent-history/issues/624)) ([aa681e7](https://github.com/rknightion/agent-history/commit/aa681e7c57bb7fa793d0a02ff20b5f94877a0c16))
* **loops:** collect version 1 census.json receipts into loop_run_metadata ([#625](https://github.com/rknightion/agent-history/issues/625)) ([aa1ccd7](https://github.com/rknightion/agent-history/commit/aa1ccd7530a20a256d6b3d086e942f7a265e8f52))


### Bug Fixes

* **loops:** follow amended AUTHORITY.md Root lines during run handover ([#622](https://github.com/rknightion/agent-history/issues/622)) ([da36af8](https://github.com/rknightion/agent-history/commit/da36af859d9b44618f0f0720549cc3e128f36701))


### Performance Improvements

* **ci:** typecheck once and run unit tests in parallel ([#620](https://github.com/rknightion/agent-history/issues/620)) ([c075a3b](https://github.com/rknightion/agent-history/commit/c075a3b9f02d76781680e69d8af162c01ae96c63))


### Documentation

* refresh documentation for changes since v0.36.0 ([#626](https://github.com/rknightion/agent-history/issues/626)) ([f7e1ad7](https://github.com/rknightion/agent-history/commit/f7e1ad7f4901a1406cb6199c39e54ad2b4f71d69))

## [0.36.0](https://github.com/rknightion/agent-history/compare/v0.35.2...v0.36.0) (2026-12-30)


### Features

* **loops:** count merges from the run census and start runs from heredocs ([#619](https://github.com/rknightion/agent-history/issues/619)) ([fa344c0](https://github.com/rknightion/agent-history/commit/fa344c0e8d86a544e7ab6d9ec9103a5b74f103cd))


### Bug Fixes

* **opencode:** recognise the tool_blob and tool_state tables ([#615](https://github.com/rknightion/agent-history/issues/615)) ([46a73d3](https://github.com/rknightion/agent-history/commit/46a73d3d8921c715343a6a569f145aacec6296a5))
* **pricing:** price and label the DeepSeek V4.1 Flash 1214 ids ([#614](https://github.com/rknightion/agent-history/issues/614)) ([9d0fc2f](https://github.com/rknightion/agent-history/commit/9d0fc2f3eb6ba3ce0a637623aed316e840f71396))


### Documentation

* refresh documentation for changes since v0.35.2 ([#617](https://github.com/rknightion/agent-history/issues/617)) ([25bcf46](https://github.com/rknightion/agent-history/commit/25bcf463f8cc8e98e852d97ea8c77cb0393288e8))

## [0.35.2](https://github.com/rknightion/agent-history/compare/v0.35.1...v0.35.2) (2026-12-30)


### Bug Fixes

* preserve exact decimal values in loop JSON reports ([#613](https://github.com/rknightion/agent-history/issues/613)) ([36f7078](https://github.com/rknightion/agent-history/commit/36f70785471d49e0728bbd3e16927d12e48af669))


### Documentation

* refresh documentation for changes since v0.35.0 ([#610](https://github.com/rknightion/agent-history/issues/610)) ([561a033](https://github.com/rknightion/agent-history/commit/561a033ea5236de4afd0b31a9acd722d382f4d90))

## [0.35.1](https://github.com/rknightion/agent-history/compare/v0.35.0...v0.35.1) (2026-12-30)


### Bug Fixes

* emit one JSON document and honour explicit configuration paths ([#607](https://github.com/rknightion/agent-history/issues/607)) ([a2260b1](https://github.com/rknightion/agent-history/commit/a2260b1a235ba2b2b8534a2e360da6db818a1e30))

## [0.35.0](https://github.com/rknightion/agent-history/compare/v0.34.0...v0.35.0) (2026-12-29)


### Features

* recognise three public repositories by full slug in presentation mode ([#604](https://github.com/rknightion/agent-history/issues/604)) ([3b99395](https://github.com/rknightion/agent-history/commit/3b993950fd3e5ab34ad9fd2fdf155efc0e1c3417))


### Bug Fixes

* align SQL conversation triggers and token accounting with the collector ([#597](https://github.com/rknightion/agent-history/issues/597)) ([688a450](https://github.com/rknightion/agent-history/commit/688a450a7ae93cf8a9a3c052765373f85fa1bdf1))
* count only child work when reading incremental forks ([#593](https://github.com/rknightion/agent-history/issues/593)) ([ec92eb1](https://github.com/rknightion/agent-history/commit/ec92eb120440a35d85ab1e084c9b2f3f07083dc5))
* preserve live worker links and finish replaced runs ([#591](https://github.com/rknightion/agent-history/issues/591)) ([6b44a23](https://github.com/rknightion/agent-history/commit/6b44a2389b796b51c7d8afe546aea0861703f187))
* recognise four additional workflow refusal codes by tool ([#599](https://github.com/rknightion/agent-history/issues/599)) ([b7b4433](https://github.com/rknightion/agent-history/commit/b7b4433fe77ba0dcaf53a180df0506951a63796b))
* use public OpenTelemetry log APIs and declare the supported SDK floor ([#600](https://github.com/rknightion/agent-history/issues/600)) ([d1e4bed](https://github.com/rknightion/agent-history/commit/d1e4beda5b17dd30e70acedcba488243f6740791))
* use the same task header grammar in live run readers ([#595](https://github.com/rknightion/agent-history/issues/595)) ([172ab1f](https://github.com/rknightion/agent-history/commit/172ab1f8d3fc31ea9d1cac8e94b0dd503bbf9ac8))
* validate reader contexts and report configuration read errors ([#596](https://github.com/rknightion/agent-history/issues/596)) ([bfd3f5d](https://github.com/rknightion/agent-history/commit/bfd3f5df684d980d2c7831eacb8f962603dc8512))


### Performance Improvements

* materialise each dirty session rollup once ([#598](https://github.com/rknightion/agent-history/issues/598)) ([904da1b](https://github.com/rknightion/agent-history/commit/904da1bf597b01914be6ed201e37597b1d14e0c3))
* reuse pinned parent directories during the hourly census ([#592](https://github.com/rknightion/agent-history/issues/592)) ([37d4a33](https://github.com/rknightion/agent-history/commit/37d4a33ac0f686b76498000cfc57a8a116c5cdb1))


### Documentation

* refresh documentation for changes since v0.34.0 ([#601](https://github.com/rknightion/agent-history/issues/601)) ([d5a7e6d](https://github.com/rknightion/agent-history/commit/d5a7e6d6f635aa742ceec5da35a0eaf589e2ed40))

## [0.34.0](https://github.com/rknightion/agent-history/compare/v0.33.1...v0.34.0) (2026-12-29)


### Features

* **metrics:** make hot retention window and exclusions configurable ([#585](https://github.com/rknightion/agent-history/issues/585)) ([d7e8e4b](https://github.com/rknightion/agent-history/commit/d7e8e4bab8367bb9af7652e690fb2c05a9124550))

## [0.33.1](https://github.com/rknightion/agent-history/compare/v0.33.0...v0.33.1) (2026-12-28)


### Bug Fixes

* **analytics:** price routing report lanes in one pass ([#575](https://github.com/rknightion/agent-history/issues/575)) ([ad55735](https://github.com/rknightion/agent-history/commit/ad557355099445a3f29f62f94f847d2c01eabd2a))
* **codex:** recognise compaction items and count forwarded Guardian usage ([#574](https://github.com/rknightion/agent-history/issues/574)) ([13fd41e](https://github.com/rknightion/agent-history/commit/13fd41e3eb4ad5dbd06a4299d4f583f019d1d209))


### Performance Improvements

* **loops:** search worker output once per Orca lane and relaunch check ([#579](https://github.com/rknightion/agent-history/issues/579)) ([4074c95](https://github.com/rknightion/agent-history/commit/4074c95e137729d2464b4477c22620d0f8929619))
* **loops:** stop loop progress and executor lookup re-reading transcripts ([#578](https://github.com/rknightion/agent-history/issues/578)) ([1b6a6db](https://github.com/rknightion/agent-history/commit/1b6a6dbe00df414be0ec23487aa16d42a59c907b))
* **postpass:** read tool output only for changed sessions when refreshing Orca ids ([#577](https://github.com/rknightion/agent-history/issues/577)) ([3384fec](https://github.com/rknightion/agent-history/commit/3384fecb66d0e39dfd27580ea2dca6df6187c5e6))


### Documentation

* refresh documentation for changes since da7f67ed25a4 ([#576](https://github.com/rknightion/agent-history/issues/576)) ([ad05d91](https://github.com/rknightion/agent-history/commit/ad05d9164996b99bc64ce2354bc290d9c36cdfef))
* refresh documentation for changes since v0.32.0 ([#572](https://github.com/rknightion/agent-history/issues/572)) ([da7f67e](https://github.com/rknightion/agent-history/commit/da7f67ed25a4606d95c522320518d37c31f052dd))

## [0.33.0](https://github.com/rknightion/agent-history/compare/v0.32.0...v0.33.0) (2026-12-28)


### Features

* **config:** skip CI polling for named retired repositories ([#568](https://github.com/rknightion/agent-history/issues/568)) ([3a47836](https://github.com/rknightion/agent-history/commit/3a47836a66afcd81ae497e36d5be93ef4eec76d4))


### Bug Fixes

* respect git ignores when scanning worktree roots ([#569](https://github.com/rknightion/agent-history/issues/569)) ([1ffc3d2](https://github.com/rknightion/agent-history/commit/1ffc3d22c5bbf90462caf0216f2cd6156711e9ca))


### Documentation

* link search and setup from the overview ([#566](https://github.com/rknightion/agent-history/issues/566)) ([96494da](https://github.com/rknightion/agent-history/commit/96494da41a0585da72069ce05f05c0bb3f596e4b))

## [0.32.0](https://github.com/rknightion/agent-history/compare/v0.31.2...v0.32.0) (2026-12-27)


### Features

* read optional native compaction durations from pi checkpoints ([#562](https://github.com/rknightion/agent-history/issues/562)) ([5723c4c](https://github.com/rknightion/agent-history/commit/5723c4c5b78f3bae803c39682be2cc3f9013349c))


### Bug Fixes

* align raw wait results with the Python classifier ([#561](https://github.com/rknightion/agent-history/issues/561)) ([be7a536](https://github.com/rknightion/agent-history/commit/be7a5362afa9e4b9b854855c448b919a934457cd))


### Performance Improvements

* plan refresh queries for the dirty batch and reuse repository names ([#559](https://github.com/rknightion/agent-history/issues/559)) ([fe1f50a](https://github.com/rknightion/agent-history/commit/fe1f50a10396ae21d86674bea6493de46ceea95c))


### Documentation

* refresh documentation for changes since v0.31.2 ([#563](https://github.com/rknightion/agent-history/issues/563)) ([f9292c4](https://github.com/rknightion/agent-history/commit/f9292c4dddbf0601e4dc453f4aebb2a5328ca5b7))

## [0.31.2](https://github.com/rknightion/agent-history/compare/v0.31.1...v0.31.2) (2026-12-26)


### Documentation

* refresh documentation for changes since 43501352d977 ([#550](https://github.com/rknightion/agent-history/issues/550)) ([805c35a](https://github.com/rknightion/agent-history/commit/805c35a1360d667293e2e22bf3706bd9b92be8a9))

## [0.31.1](https://github.com/rknightion/agent-history/compare/v0.31.0...v0.31.1) (2026-12-26)


### Bug Fixes

* **alerts:** make a stale index a warning held for 30 minutes ([#544](https://github.com/rknightion/agent-history/issues/544)) ([98e1f22](https://github.com/rknightion/agent-history/commit/98e1f22e347e7619de0de6c820dfd2e235466620))
* **efficiency:** count Poll time for explicit code-mode sleeps ([#535](https://github.com/rknightion/agent-history/issues/535)) ([8902660](https://github.com/rknightion/agent-history/commit/8902660c13708ab978992c58399bdc227fae48f2))
* **loops:** link runs whose folder no recorded write created ([#546](https://github.com/rknightion/agent-history/issues/546)) ([949490e](https://github.com/rknightion/agent-history/commit/949490e65033259783952ba89ecf84c2ac416f16))
* **pricing:** price the OpenCode fast model ids ([#532](https://github.com/rknightion/agent-history/issues/532)) ([ccdf1f0](https://github.com/rknightion/agent-history/commit/ccdf1f05e29e24528200a31981985f2a77cfa78b))
* **reader:** explain missing psql and container alternatives ([#533](https://github.com/rknightion/agent-history/issues/533)) ([b354eac](https://github.com/rknightion/agent-history/commit/b354eac83cdf82130b90245d38610bd277b69106))
* record interrupted OpenCode calls and seed a codex-auto-review price ([#549](https://github.com/rknightion/agent-history/issues/549)) ([256d663](https://github.com/rknightion/agent-history/commit/256d6634c1236bd3a6c0b627628c62daa3670cf0))
* separate wait outcomes from the command target ([#541](https://github.com/rknightion/agent-history/issues/541)) ([1e97f4c](https://github.com/rknightion/agent-history/commit/1e97f4c668c65e9313e41398984701a3c503b592))


### Performance Improvements

* **index:** reuse pending pi matches and index eligible tool errors ([#534](https://github.com/rknightion/agent-history/issues/534)) ([e15fb0f](https://github.com/rknightion/agent-history/commit/e15fb0f8a53e9680e37e3cc6b7a79b3eb2350578))
* reuse recent state when the catalogue is unchanged ([#539](https://github.com/rknightion/agent-history/issues/539)) ([3386ae8](https://github.com/rknightion/agent-history/commit/3386ae8414a732f98fb26075b14fad7646d2eee7))


### Documentation

* refresh documentation for changes since 2c6c79a9a274 ([#548](https://github.com/rknightion/agent-history/issues/548)) ([4350135](https://github.com/rknightion/agent-history/commit/43501352d977355f2b561e60edd345fc5c616cd5))
* refresh documentation for changes since 4d8c8f91fc89 ([#542](https://github.com/rknightion/agent-history/issues/542)) ([f6ed23d](https://github.com/rknightion/agent-history/commit/f6ed23d30e19f5846730a71494cd13be0afdba03))
* refresh documentation for changes since 6dc5e325f956 ([#536](https://github.com/rknightion/agent-history/issues/536)) ([4d8c8f9](https://github.com/rknightion/agent-history/commit/4d8c8f91fc89b663d7f16e24cbfe822885e8e4b6))
* refresh documentation for changes since 9cc702eb3b19 ([#530](https://github.com/rknightion/agent-history/issues/530)) ([6dc5e32](https://github.com/rknightion/agent-history/commit/6dc5e325f956691d2c363d31fed3562f774f5f8b))
* refresh documentation for changes since f6ed23d30e19 ([#545](https://github.com/rknightion/agent-history/issues/545)) ([2c6c79a](https://github.com/rknightion/agent-history/commit/2c6c79a9a274fa080a0a8d91c26b2d9a79bf0ab7))

## [0.31.0](https://github.com/rknightion/agent-history/compare/v0.30.5...v0.31.0) (2026-12-25)


### Features

* **mcp:** add offset, limit and kinds paging to session tool ([#528](https://github.com/rknightion/agent-history/issues/528)) ([80144bf](https://github.com/rknightion/agent-history/commit/80144bfd4f261a61c455ba8ff0572483fd5807bf))
* **telemetry:** add named spans for index post-pass and embed candidate steps ([#525](https://github.com/rknightion/agent-history/issues/525)) ([778fb8f](https://github.com/rknightion/agent-history/commit/778fb8fe704e86b1028048fa123beb7d85bca560))


### Bug Fixes

* **cli:** send sql text to the server as one command ([#529](https://github.com/rknightion/agent-history/issues/529)) ([b942e7c](https://github.com/rknightion/agent-history/commit/b942e7cdebe35ddd6600f1cd0f89486df5bc13ec))
* **efficiency,search,model:** bound unscoped efficiency summaries, unify vector weight, and drop unused model symbols ([#526](https://github.com/rknightion/agent-history/issues/526)) ([d0218fa](https://github.com/rknightion/agent-history/commit/d0218fa67d6364e7ea8e8cb65e4b68660e02630e))
* **efficiency:** recognise native Antigravity/OpenCode lanes and Orca members in root gauges ([#527](https://github.com/rknightion/agent-history/issues/527)) ([d0fba74](https://github.com/rknightion/agent-history/commit/d0fba741b96c3347795b9ebc4348370bda561698))
* **parser:** recognise Antigravity step response_id ([#517](https://github.com/rknightion/agent-history/issues/517)) ([4316978](https://github.com/rknightion/agent-history/commit/431697874ee02fc70d78e1c70cef33a9a433aa35))
* **quickstart,dashboards:** profile optional compose workers, use bm25-search, and link archive dashboard ([#522](https://github.com/rknightion/agent-history/issues/522)) ([6574168](https://github.com/rknightion/agent-history/commit/65741686805a4b75b499032c3a8b379e45f540ce))


### Performance Improvements

* **collect:** parallelise git fetch and CI queries with per-step timings ([#524](https://github.com/rknightion/agent-history/issues/524)) ([d29b0dc](https://github.com/rknightion/agent-history/commit/d29b0dc1dac576cfbc0e06fd8287ea3b7f49e5d9))
* **metrics:** cache cold archive walks, index counter keys, and skip unchanged efficiency saves ([#520](https://github.com/rknightion/agent-history/issues/520)) ([f996505](https://github.com/rknightion/agent-history/commit/f9965053205708cbfed9ac947a8cfbb4bc4a8e80))
* **schema:** add partial index on ah.request_progress (session_id, response_id) ([#523](https://github.com/rknightion/agent-history/issues/523)) ([714a4fd](https://github.com/rknightion/agent-history/commit/714a4fdbaf9e8c9690d087f8743d1ceac473a926))


### Documentation

* refresh documentation for changes since 7790561ca124 ([#518](https://github.com/rknightion/agent-history/issues/518)) ([9cc702e](https://github.com/rknightion/agent-history/commit/9cc702eb3b19731da2f0ef002f0a42d9ec139c4e))
* refresh documentation for changes since ae86bab28e0b ([#514](https://github.com/rknightion/agent-history/issues/514)) ([7790561](https://github.com/rknightion/agent-history/commit/7790561ca124da2c7885355891846130d15ae669))

## [0.30.5](https://github.com/rknightion/agent-history/compare/v0.30.4...v0.30.5) (2026-12-24)


### Bug Fixes

* **efficiency:** classify Codex shell tool commands consistently in Python and SQL ([#509](https://github.com/rknightion/agent-history/issues/509)) ([a6b726e](https://github.com/rknightion/agent-history/commit/a6b726e2a5650069f79cf72c5fbdc12bbfd5440e))
* **reader:** round capped similar-prompt rates down to avoid overstating lower bound ([#511](https://github.com/rknightion/agent-history/issues/511)) ([fecba9f](https://github.com/rknightion/agent-history/commit/fecba9f553723092d4e2b0566b81a099a6d9198a))


### Documentation

* refresh documentation for changes since 13d6cb5409c2 ([#504](https://github.com/rknightion/agent-history/issues/504)) ([ae86bab](https://github.com/rknightion/agent-history/commit/ae86bab28e0b6e60255b30820cb9e75350318b39))

## [0.30.4](https://github.com/rknightion/agent-history/compare/v0.30.3...v0.30.4) (2026-12-23)


### Bug Fixes

* **claude:** link untimed mismatches when their timestamp arrives ([#482](https://github.com/rknightion/agent-history/issues/482)) ([fdecd93](https://github.com/rknightion/agent-history/commit/fdecd93df347321b1fa4067e4866f7245b983502))
* **efficiency:** count explicit tests and builds in simple shell lists ([#497](https://github.com/rknightion/agent-history/issues/497)) ([d86ea43](https://github.com/rknightion/agent-history/commit/d86ea435dac2f37ffc1133af08641e2601209806))
* **mcp:** retry summary search without a vector on timeout ([#492](https://github.com/rknightion/agent-history/issues/492)) ([dc867f8](https://github.com/rknightion/agent-history/commit/dc867f89fec38b67c9f477638b1a9b7cea962c27))
* **search:** allow CLI queries without MCP installed ([#486](https://github.com/rknightion/agent-history/issues/486)) ([a7c70b7](https://github.com/rknightion/agent-history/commit/a7c70b7ed683f8821d3dc76065da2c147f9fc8dc))
* **search:** fall back for invalid legacy embedding configuration ([#499](https://github.com/rknightion/agent-history/issues/499)) ([4d5a819](https://github.com/rknightion/agent-history/commit/4d5a8197157425edf59e7370a9454cfffdbdfdc1))
* **telemetry:** retry first metric callback registration ([#478](https://github.com/rknightion/agent-history/issues/478)) ([a11d598](https://github.com/rknightion/agent-history/commit/a11d598c48f662c78e9abab4f38cbcdb149618fe))


### Documentation

* refresh documentation for changes since 795e0ed7ffa4 ([#495](https://github.com/rknightion/agent-history/issues/495)) ([13d6cb5](https://github.com/rknightion/agent-history/commit/13d6cb5409c23b1669df3f2a0ab0e8f1f528714b))
* refresh documentation for changes since v0.30.3 ([#484](https://github.com/rknightion/agent-history/issues/484)) ([795e0ed](https://github.com/rknightion/agent-history/commit/795e0ed7ffa46ce0129e94e1662648ea18f30652))

## [0.30.3](https://github.com/rknightion/agent-history/compare/v0.30.2...v0.30.3) (2026-12-23)


### Bug Fixes

* **dashboards:** keep openbao-plugin-secrets-cloudflare readable in presentation mode ([#476](https://github.com/rknightion/agent-history/issues/476)) ([e4a493c](https://github.com/rknightion/agent-history/commit/e4a493c3ff777f28d04b2da265b6745a780016cf))

## [0.30.2](https://github.com/rknightion/agent-history/compare/v0.30.1...v0.30.2) (2026-12-23)


### Bug Fixes

* **dashboards:** keep openbao-plugin-secrets-grafana readable in presentation mode ([#470](https://github.com/rknightion/agent-history/issues/470)) ([8f97287](https://github.com/rknightion/agent-history/commit/8f97287a5c221b1d0557b49d22e585d1a145712d))
* price the bare deepseek-flash model id ([#456](https://github.com/rknightion/agent-history/issues/456)) ([408545f](https://github.com/rknightion/agent-history/commit/408545fa0d8275770ce40d63094aaeaf8b65b957))
* **pricing:** price gemini-helium-high ([#449](https://github.com/rknightion/agent-history/issues/449)) ([640f46c](https://github.com/rknightion/agent-history/commit/640f46c878168baed2cfee7e19c1297c2bca9b3e))
* show similar-prompt rates in rules --similar ([#455](https://github.com/rknightion/agent-history/issues/455)) ([6aecc9a](https://github.com/rknightion/agent-history/commit/6aecc9a4cb1402e167dee144c693c08bdcbd2b72))


### Documentation

* add the documentation review rule to AGENTS.md ([#462](https://github.com/rknightion/agent-history/issues/462)) ([b00e1f1](https://github.com/rknightion/agent-history/commit/b00e1f18539cf3fe2f8470b3bfc10dbe98212603))
* refresh documentation for changes since 65abc45582c4 ([#471](https://github.com/rknightion/agent-history/issues/471)) ([f1b89a8](https://github.com/rknightion/agent-history/commit/f1b89a8bd95c7a376756572f8fe90cdde90d13a3))
* refresh documentation for changes since f1129664fc40 ([#458](https://github.com/rknightion/agent-history/issues/458)) ([65abc45](https://github.com/rknightion/agent-history/commit/65abc45582c40368ce6c07824a301dc887953d2c))
* refresh documentation for changes since v0.30.1 ([#451](https://github.com/rknightion/agent-history/issues/451)) ([f112966](https://github.com/rknightion/agent-history/commit/f1129664fc40de6863bdad107b7b27cfdce9a838))

## [0.30.1](https://github.com/rknightion/agent-history/compare/v0.30.0...v0.30.1) (2026-12-22)


### Bug Fixes

* build the image from uv.lock and check it before merge ([#439](https://github.com/rknightion/agent-history/issues/439)) ([5919bdf](https://github.com/rknightion/agent-history/commit/5919bdf071b7555b9cc1f5ed93f7c0a7304dd695))
* **dashboards:** drop the retired Jevgrep tab ([#441](https://github.com/rknightion/agent-history/issues/441)) ([f1180e7](https://github.com/rknightion/agent-history/commit/f1180e7fa8e27c88d1937e90d602364dd7416e51))
* **efficiency:** label root calls with the protocol of the run they fall in ([#436](https://github.com/rknightion/agent-history/issues/436)) ([b44c2e8](https://github.com/rknightion/agent-history/commit/b44c2e8e70823bc4bbb627315cf4fe4a7a1df496))
* **enrich:** count systemic failures in the enrichment step metric ([#437](https://github.com/rknightion/agent-history/issues/437)) ([c0303a7](https://github.com/rknightion/agent-history/commit/c0303a7db484930969ff33e3d333127867811169))
* **mcp:** say when a response is unscoped, and honour --format json ([#440](https://github.com/rknightion/agent-history/issues/440)) ([c664842](https://github.com/rknightion/agent-history/commit/c664842c3284f6b596ac02668cc9e7f84d56098d))
* **parse:** close OpenCode, Antigravity and Claude fork parser gaps ([#432](https://github.com/rknightion/agent-history/issues/432)) ([7a8bf18](https://github.com/rknightion/agent-history/commit/7a8bf182281789ec7ca19b6dec2cd4d2534fd536))
* **parse:** link a Claude fork whose first matching record has no timestamp ([#438](https://github.com/rknightion/agent-history/issues/438)) ([1ae4c07](https://github.com/rknightion/agent-history/commit/1ae4c0704c541844e097f62a23c1026cbce24a32))


### Performance Improvements

* **leak-scan:** scan repeated lines once and skip blobs already found clean ([#442](https://github.com/rknightion/agent-history/issues/442)) ([1907f6d](https://github.com/rknightion/agent-history/commit/1907f6df6b517981b5af2722ba86ddc4ca7a260d))


### Documentation

* refresh documentation for changes since v0.30.0 ([#435](https://github.com/rknightion/agent-history/issues/435)) ([f1a0186](https://github.com/rknightion/agent-history/commit/f1a01865d9b9eb92f1db6f6481eef4dfc5127d93))

## [0.30.0](https://github.com/rknightion/agent-history/compare/v0.29.2...v0.30.0) (2026-12-21)


### Features

* **pricing:** price Claude Opus 5.6 and Sonnet 5.6 ([#429](https://github.com/rknightion/agent-history/issues/429)) ([ec2a869](https://github.com/rknightion/agent-history/commit/ec2a869a19038dd783f744dc77603639711e267c))

## [0.29.2](https://github.com/rknightion/agent-history/compare/v0.29.1...v0.29.2) (2026-12-21)


### Bug Fixes

* **analytics:** count Codex MCP calls in feature usage and unused features ([#424](https://github.com/rknightion/agent-history/issues/424)) ([a8811b0](https://github.com/rknightion/agent-history/commit/a8811b0c8b4e13275b946bbbadfe53c59db28c67))

## [0.29.1](https://github.com/rknightion/agent-history/compare/v0.29.0...v0.29.1) (2026-12-21)


### Bug Fixes

* **analytics:** resolve pi lane detail once per loop summary query ([#421](https://github.com/rknightion/agent-history/issues/421)) ([0f667df](https://github.com/rknightion/agent-history/commit/0f667df1eb628c4b15a602459d9080131322f59d))
* **grafana:** align catalogue and archive panels with session evidence ([#420](https://github.com/rknightion/agent-history/issues/420)) ([2d11061](https://github.com/rknightion/agent-history/commit/2d1106129ca69646f537db3d894494c03b614ae9))
* **parse-claude:** recognise call-started and curious-sprout records ([#416](https://github.com/rknightion/agent-history/issues/416)) ([65f6541](https://github.com/rknightion/agent-history/commit/65f6541b3b10e4796916b45e6f2d9e9c1a1a5f84))
* **pricing:** price gemini-helium-medium and gemini-helium-tiered-xhigh ([#417](https://github.com/rknightion/agent-history/issues/417)) ([68b889e](https://github.com/rknightion/agent-history/commit/68b889e0aa4c391e9f3312984989ca0d0eff6418))


### Documentation

* refresh documentation for changes since 7ed65fceeb95 ([#423](https://github.com/rknightion/agent-history/issues/423)) ([f793d2b](https://github.com/rknightion/agent-history/commit/f793d2bae52f130c73cbfa6db86e1c380a484214))
* refresh documentation for changes since v0.29.0 ([#419](https://github.com/rknightion/agent-history/issues/419)) ([7ed65fc](https://github.com/rknightion/agent-history/commit/7ed65fceeb95330d65c238f87f6911d2f084f86d))

## [0.29.0](https://github.com/rknightion/agent-history/compare/v0.28.2...v0.29.0) (2026-12-21)


### Features

* **catalogue:** classify pi compactions and add a compaction view ([#415](https://github.com/rknightion/agent-history/issues/415)) ([a4b3af3](https://github.com/rknightion/agent-history/commit/a4b3af37064ca6815d8ec9b222dd24424b23b18d))


### Documentation

* publish the documentation site on m7kni.io ([#410](https://github.com/rknightion/agent-history/issues/410)) ([3ffb8eb](https://github.com/rknightion/agent-history/commit/3ffb8eb109f8bbc4d12d3f6039db5a84baf33b6e))

## [0.28.2](https://github.com/rknightion/agent-history/compare/v0.28.1...v0.28.2) (2026-12-20)


### Bug Fixes

* **accounting:** resolve chained pi resumes to the original lane ([#408](https://github.com/rknightion/agent-history/issues/408)) ([b401994](https://github.com/rknightion/agent-history/commit/b401994a578c1db31246b6b27dab799eda4b017b))

## [0.28.1](https://github.com/rknightion/agent-history/compare/v0.28.0...v0.28.1) (2026-12-20)


### Bug Fixes

* **loops:** keep authority rewrites from splitting runs, parse Measures merges and capture drain outcomes ([#407](https://github.com/rknightion/agent-history/issues/407)) ([c2c5f38](https://github.com/rknightion/agent-history/commit/c2c5f389745adb8223b7fcd38d8d935592b344d7))


### Documentation

* optimise README and architecture diagram for GitHub discoverability ([#403](https://github.com/rknightion/agent-history/issues/403)) ([eed1235](https://github.com/rknightion/agent-history/commit/eed1235beaaa7b51a049c77df6f3fd8f4301f5d3))

## [0.28.0](https://github.com/rknightion/agent-history/compare/v0.27.0...v0.28.0) (2026-12-20)


### Features

* **antigravity:** ingest forked .agy.jsonl files as fork continuations ([#402](https://github.com/rknightion/agent-history/issues/402)) ([a1365f2](https://github.com/rknightion/agent-history/commit/a1365f2321e7fa6d44949068afca7c92f3f8fda6))


### Performance Improvements

* **schema:** index source_id across all loader-owned tables ([#400](https://github.com/rknightion/agent-history/issues/400)) ([17cfcc8](https://github.com/rknightion/agent-history/commit/17cfcc8d6e46af07e810a7a44658755bf855d120))

## [0.27.0](https://github.com/rknightion/agent-history/compare/v0.26.1...v0.27.0) (2026-12-20)


### Features

* **antigravity:** parse run_command exit codes, raw_line records, empty reports and notify lag ([#394](https://github.com/rknightion/agent-history/issues/394)) ([ecc8e74](https://github.com/rknightion/agent-history/commit/ecc8e74ea905fd6f15cbb0140f07b8cfb20e3716))
* **claude:** capture safe action context for blocked REPL tool calls ([#396](https://github.com/rknightion/agent-history/issues/396)) ([ac98b32](https://github.com/rknightion/agent-history/commit/ac98b3297d51e06d0e7a5ced8e09d09c0917521b))
* **loops:** improve repo attribution and add ah.v_live_loops view ([#398](https://github.com/rknightion/agent-history/issues/398)) ([d695c8d](https://github.com/rknightion/agent-history/commit/d695c8d99348a2f661ccf3756a655312cd426213))


### Bug Fixes

* **claude:** harden REPL redaction, ReDoS bounds, PG sanitization, and parser ([#399](https://github.com/rknightion/agent-history/issues/399)) ([794560c](https://github.com/rknightion/agent-history/commit/794560ca4ff6d93c5c8583e9b73ab0c4d9dd402a))
* **opencode:** skip hooks nested_call rows when native export covers the session ([#393](https://github.com/rknightion/agent-history/issues/393)) ([ab97c08](https://github.com/rknightion/agent-history/commit/ab97c082397cb8a4f1ffe95f2c879b6560c1d111))
* **schema:** include detail in parse_issue unique key ([#395](https://github.com/rknightion/agent-history/issues/395)) ([6d3122f](https://github.com/rknightion/agent-history/commit/6d3122fab548b3537b87df5fe8299a2e400ea0bb))

## [0.26.1](https://github.com/rknightion/agent-history/compare/v0.26.0...v0.26.1) (2026-12-19)


### Bug Fixes

* **loops:** attribute execution, dispatched workers and explicit merge totals ([#388](https://github.com/rknightion/agent-history/issues/388)) ([2e0e1ae](https://github.com/rknightion/agent-history/commit/2e0e1ae6583b77f172ae0401a14d65fc3ccb0064))

## [0.26.0](https://github.com/rknightion/agent-history/compare/v0.25.0...v0.26.0) (2026-12-19)


### Features

* **loops:** record v5.5 run folders by their declared protocol ([#383](https://github.com/rknightion/agent-history/issues/383)) ([f9c8f2a](https://github.com/rknightion/agent-history/commit/f9c8f2af9302ca0cd2b03dbd26aa59fd45523047))


### Bug Fixes

* **opencode:** recognise automation.timeout and the blob_ref_v2 table ([#386](https://github.com/rknightion/agent-history/issues/386)) ([8416702](https://github.com/rknightion/agent-history/commit/84167025d8afcd972a93e4e3100332245d7bbbc5))

## [0.25.0](https://github.com/rknightion/agent-history/compare/v0.24.1...v0.25.0) (2026-12-15)


### Features

* report observed loop outcomes and accept v3 candidate returns ([#357](https://github.com/rknightion/agent-history/issues/357)) ([d712669](https://github.com/rknightion/agent-history/commit/d7126691288762ac0ab7455c4e7c3206608757b1))

## [0.24.1](https://github.com/rknightion/agent-history/compare/v0.24.0...v0.24.1) (2026-12-13)


### Bug Fixes

* **load:** fill session machines once per pass, not per source ([#346](https://github.com/rknightion/agent-history/issues/346)) ([8d5d8d7](https://github.com/rknightion/agent-history/commit/8d5d8d7b0e62bb6b9f2773a3c3038f16273e6c4d))

## [0.24.0](https://github.com/rknightion/agent-history/compare/v0.23.0...v0.24.0) (2026-12-13)


### Features

* **load:** fill a NULL machine from a late host sidecar ([#345](https://github.com/rknightion/agent-history/issues/345)) ([551675e](https://github.com/rknightion/agent-history/commit/551675e7849266ebb93528008a1240a2dbf0e7db))
* **metrics:** report recent shared-namespace sessions with no machine ([#344](https://github.com/rknightion/agent-history/issues/344)) ([a1cdfd4](https://github.com/rknightion/agent-history/commit/a1cdfd42c27282f6197ab23a3a5c43643f42f85b))
* price GPT-6.3 Astra ([#342](https://github.com/rknightion/agent-history/issues/342)) ([5283d33](https://github.com/rknightion/agent-history/commit/5283d33e3609befbccf6172c63df511613d190ea))

## [0.23.0](https://github.com/rknightion/agent-history/compare/v0.22.0...v0.23.0) (2026-12-13)


### Features

* **load:** fill the machine of shared namespaces from host sidecars ([#339](https://github.com/rknightion/agent-history/issues/339)) ([23adcfc](https://github.com/rknightion/agent-history/commit/23adcfc9d88afef671d4cd213e4ad348e4807df4))


### Documentation

* **dashboards:** neutral wording in two code comments ([#340](https://github.com/rknightion/agent-history/issues/340)) ([4acee46](https://github.com/rknightion/agent-history/commit/4acee46e278151ccce0bc7dfe3be0563d3a0197b))

## [0.22.0](https://github.com/rknightion/agent-history/compare/v0.21.2...v0.22.0) (2026-12-13)


### Features

* add git.repo_roots discovery and link remote Orca workers ([#328](https://github.com/rknightion/agent-history/issues/328)) ([bd66522](https://github.com/rknightion/agent-history/commit/bd665223105c0d4623e601c7b73a0703822622dd))
* **antigravity:** fill session model_provider from the planner model ([#338](https://github.com/rknightion/agent-history/issues/338)) ([26b0027](https://github.com/rknightion/agent-history/commit/26b0027d0c392dafc3b61b1ffe6723dc1f054efc))


### Bug Fixes

* **collector:** skip absent configured checkouts in loop_run_metadata ([#333](https://github.com/rknightion/agent-history/issues/333)) ([434f589](https://github.com/rknightion/agent-history/commit/434f589e6583130fe02d3fc07ca758f99a26eaac))

## [0.21.2](https://github.com/rknightion/agent-history/compare/v0.21.1...v0.21.2) (2026-12-11)


### Bug Fixes

* **opencode:** recognise the env_secret schema table ([#321](https://github.com/rknightion/agent-history/issues/321)) ([54a9dc4](https://github.com/rknightion/agent-history/commit/54a9dc46569803cfd2506dacb8af1dd0592fece2))

## [0.21.1](https://github.com/rknightion/agent-history/compare/v0.21.0...v0.21.1) (2026-12-11)


### Bug Fixes

* pass ruff 0.17.7 and ty 1.4.0 ([#317](https://github.com/rknightion/agent-history/issues/317)) ([212236d](https://github.com/rknightion/agent-history/commit/212236dbe35d55d0915d636beb650e82015dd603))


### Performance Improvements

* **enrich:** keep every slot busy and honour Retry-After ([#319](https://github.com/rknightion/agent-history/issues/319)) ([ec500fd](https://github.com/rknightion/agent-history/commit/ec500fd43ecde138ee862f449c8985bcd53460b2))

## [0.21.0](https://github.com/rknightion/agent-history/compare/v0.20.0...v0.21.0) (2026-12-11)


### Features

* **tags:** read Decisions topics at probability 0.9 ([#315](https://github.com/rknightion/agent-history/issues/315)) ([50ed81c](https://github.com/rknightion/agent-history/commit/50ed81c727731d6afb33db629e617e38a763d60d))

## [0.20.0](https://github.com/rknightion/agent-history/compare/v0.19.1...v0.20.0) (2026-12-10)


### Features

* add workspace discovery, Orca repo roots, fanout classification and run grouping ([#296](https://github.com/rknightion/agent-history/issues/296)) ([27e3c4e](https://github.com/rknightion/agent-history/commit/27e3c4e0af2a5fc10f353ae3677c0c792908f7cd))
* admit missing run refusal codes and add deterministic guard_code projector ([#295](https://github.com/rknightion/agent-history/issues/295)) ([300720d](https://github.com/rknightion/agent-history/commit/300720daa9557f949c7e26db100326fe218b7adf))
* **catalogue:** add enrichment schema and tag vocabulary, retire journal-sync ([#309](https://github.com/rknightion/agent-history/issues/309)) ([807edd8](https://github.com/rknightion/agent-history/commit/807edd8438cb92ed8f78a198e434edf98827996c))
* **catalogue:** add manual session tags and a per-tag daily cost view ([#313](https://github.com/rknightion/agent-history/issues/313)) ([5f09569](https://github.com/rknightion/agent-history/commit/5f09569f885ed998ca2fee146052af4ea902d311))
* **catalogue:** add the enrich worker for session summaries and topic tags ([#312](https://github.com/rknightion/agent-history/issues/312)) ([8c73f88](https://github.com/rknightion/agent-history/commit/8c73f88d25af4ab9f4d59e8ebd17f227b1d360a0))
* **parsers:** capture continuations, compaction telemetry, error events and bookkeeping types across all five harnesses ([#298](https://github.com/rknightion/agent-history/issues/298)) ([c1e0e37](https://github.com/rknightion/agent-history/commit/c1e0e37a2f6610db159f9cc5a6628bee452ec70b))


### Bug Fixes

* **alerts:** measure hot retention backlog by oldest hot file age ([#288](https://github.com/rknightion/agent-history/issues/288)) ([27fd6f3](https://github.com/rknightion/agent-history/commit/27fd6f3bba85f0550d74bfa67411580c061c5fbc))
* **antigravity:** treat the INVALID step status as known ([#292](https://github.com/rknightion/agent-history/issues/292)) ([d6b2d73](https://github.com/rknightion/agent-history/commit/d6b2d73e931ca1a6f0c3b20a1135e78edc17d2e9))
* **opencode:** recognise OpenCode 2.5.0 artifact and codemode_repl schema tables ([#297](https://github.com/rknightion/agent-history/issues/297)) ([883f913](https://github.com/rknightion/agent-history/commit/883f913bada0d121bbeed7e0fb46619ce61f1368))


### Documentation

* **agents:** how to delete a provisioned live alert rule ([#285](https://github.com/rknightion/agent-history/issues/285)) ([04ce2e5](https://github.com/rknightion/agent-history/commit/04ce2e508f824409cdd2cbb3cebc0721cbac2098))

## [0.19.1](https://github.com/rknightion/agent-history/compare/v0.19.0...v0.19.1) (2026-12-06)


### Bug Fixes

* **catalogue:** drop what the legacy Antigravity converter left behind ([#282](https://github.com/rknightion/agent-history/issues/282)) ([abd2c7c](https://github.com/rknightion/agent-history/commit/abd2c7c772f0f845686c56ece2bf079dd6d211eb))

## [0.19.0](https://github.com/rknightion/agent-history/compare/v0.18.0...v0.19.0) (2026-12-06)


### Features

* record MCP server and tool for Antigravity and OpenCode calls ([#278](https://github.com/rknightion/agent-history/issues/278)) ([06811d0](https://github.com/rknightion/agent-history/commit/06811d013768df5be6dea4cd887eb29950e0ba95))

## [0.18.0](https://github.com/rknightion/agent-history/compare/v0.17.1...v0.18.0) (2026-12-06)


### Features

* interpret Antigravity and OpenCode raw captures in the catalogue ([#277](https://github.com/rknightion/agent-history/issues/277)) ([2877093](https://github.com/rknightion/agent-history/commit/287709311832cb82b8aef33f2c2bea747c5b3017))


### Bug Fixes

* recognise the Claude Code api-request-route record ([#274](https://github.com/rknightion/agent-history/issues/274)) ([eb81677](https://github.com/rknightion/agent-history/commit/eb8167759e1f402fadb6472f9195496833e9241c))
* use accounted model calls in catalogue dashboards ([#272](https://github.com/rknightion/agent-history/issues/272)) ([8111bdb](https://github.com/rknightion/agent-history/commit/8111bdb63fb66bd18f4f204d9a3f162f3d2e6285))

## [0.17.1](https://github.com/rknightion/agent-history/compare/v0.17.0...v0.17.1) (2026-12-05)


### Bug Fixes

* count indexed pi lane usage once ([#270](https://github.com/rknightion/agent-history/issues/270)) ([c7faee7](https://github.com/rknightion/agent-history/commit/c7faee719cef2dbc957f8fc1853fb4788a27c08e))

## [0.17.0](https://github.com/rknightion/agent-history/compare/v0.16.1...v0.17.0) (2026-12-05)


### Features

* **run-refusals:** attribute refusal codes inside command sequences ([#262](https://github.com/rknightion/agent-history/issues/262)) ([cd8d509](https://github.com/rknightion/agent-history/commit/cd8d509cd2864b7a2ae3ac00b99e47d7b872eb12))

## [0.16.1](https://github.com/rknightion/agent-history/compare/v0.16.0...v0.16.1) (2026-12-05)


### Bug Fixes

* accept both receipt error list types ([#245](https://github.com/rknightion/agent-history/issues/245)) ([85968fc](https://github.com/rknightion/agent-history/commit/85968fc8341c8ad43b738d7a70a5e50f0eb354ca))
* disable writer aggregate custom scan and bump ParadeDB to 0.27.1 ([#258](https://github.com/rknightion/agent-history/issues/258)) ([8bf80b3](https://github.com/rknightion/agent-history/commit/8bf80b3fb1e8a0dd1402074ddb9b86d397ad9b3d))
* keep optional embedding snapshots disabled when no destination is set ([#237](https://github.com/rknightion/agent-history/issues/237)) ([4084b23](https://github.com/rknightion/agent-history/commit/4084b23b9cfcce7f3a915e28fcd1b60d0da11afb))

## [0.16.0](https://github.com/rknightion/agent-history/compare/v0.15.1...v0.16.0) (2026-12-02)


### Features

* **catalogue:** read retained review carry attestations ([#207](https://github.com/rknightion/agent-history/issues/207)) ([38eb9e9](https://github.com/rknightion/agent-history/commit/38eb9e998612b452fa997d6e45476112cfcc7493))

## [0.15.1](https://github.com/rknightion/agent-history/compare/v0.15.0...v0.15.1) (2026-12-02)


### Bug Fixes

* **pi:** retain structured refusal codes and document outcome replay ([4d5bf09](https://github.com/rknightion/agent-history/commit/4d5bf0968704360d48a1f15ae801ee8f473e6c23))

## [0.15.0](https://github.com/rknightion/agent-history/compare/v0.14.0...v0.15.0) (2026-12-02)


### Features

* **opencode:** parse native OpenCode transcripts ([#184](https://github.com/rknightion/agent-history/issues/184)) ([c634c52](https://github.com/rknightion/agent-history/commit/c634c52abdf5618184469dafc96a5e7cb981d692))
* record requested tiers and measure call generation speed ([#191](https://github.com/rknightion/agent-history/issues/191)) ([ec1c988](https://github.com/rknightion/agent-history/commit/ec1c9883105872a29353350c10dae6f39347637d))


### Bug Fixes

* **claude:** record auto mode's unchecked-script refusal as automode-unchecked ([#188](https://github.com/rknightion/agent-history/issues/188)) ([da804fd](https://github.com/rknightion/agent-history/commit/da804fd61a61cfed0e70bc3caffa7265dfafa034))

## [0.14.0](https://github.com/rknightion/agent-history/compare/v0.13.1...v0.14.0) (2026-12-01)


### Features

* **classify:** mark automation prompts and sessions ([#183](https://github.com/rknightion/agent-history/issues/183)) ([b7832b7](https://github.com/rknightion/agent-history/commit/b7832b7b0b15ff4eebbb6bc1c588e6de02bdc030))
* **load:** accept antigravity-* namespaces with the Claude parser ([#160](https://github.com/rknightion/agent-history/issues/160)) ([5f7f2d6](https://github.com/rknightion/agent-history/commit/5f7f2d63c3560e69acfdce685f9d594981c29d6e))
* **pricing:** price the Gemini 4 models Antigravity records ([#179](https://github.com/rknightion/agent-history/issues/179)) ([06ac953](https://github.com/rknightion/agent-history/commit/06ac953df89763231637de0252a0992f8b0a36c0))
* **rules:** whole-window changes, a default-branch option and host-independent repo context ([#173](https://github.com/rknightion/agent-history/issues/173)) ([a065055](https://github.com/rknightion/agent-history/commit/a065055501b5a006f32f8cd29ad4ce2d125aa760))


### Bug Fixes

* **codex:** store desktop ambient outputs as context, not orphans ([#169](https://github.com/rknightion/agent-history/issues/169)) ([7d518d4](https://github.com/rknightion/agent-history/commit/7d518d4fd36f1ffef678d096dda08de2710653fd))
* **collect:** a shallow clone is not evidence of change or of leaving the branch ([#172](https://github.com/rknightion/agent-history/issues/172)) ([ae0b287](https://github.com/rknightion/agent-history/commit/ae0b28787ef23b7bc4d8fc1e20968b8d0f518710))
* **metrics:** label Sonnet 5.5, Haiku 5.5 and Gemini models, and give Haiku 5.5 its window ([#174](https://github.com/rknightion/agent-history/issues/174)) ([5440878](https://github.com/rknightion/agent-history/commit/54408787b0d0fa485ee384cc8fcc536bc6c21a64))
* **reader:** count rule effects in one query instead of one per path ([#171](https://github.com/rknightion/agent-history/issues/171)) ([045e4c0](https://github.com/rknightion/agent-history/commit/045e4c06ea5d3827ca10f6284a77417a8af284a5))

## [0.13.1](https://github.com/rknightion/agent-history/compare/v0.13.0...v0.13.1) (2026-11-26)


### Bug Fixes

* **parse:** bound the other two shell tokenisers too ([#155](https://github.com/rknightion/agent-history/issues/155)) ([1b27ea2](https://github.com/rknightion/agent-history/commit/1b27ea2437389117aa7b2bd78518caef61226f0e))

## [0.13.0](https://github.com/rknightion/agent-history/compare/v0.12.1...v0.13.0) (2026-11-26)


### Features

* **load:** accept opencode-* namespaces with the Claude parser ([#147](https://github.com/rknightion/agent-history/issues/147)) ([5f39709](https://github.com/rknightion/agent-history/commit/5f39709039e62701325d31b6e6983af0a34ceea0))


### Bug Fixes

* **parse:** stop tokenising shell command text past 256 KiB ([#154](https://github.com/rknightion/agent-history/issues/154)) ([1f62b7a](https://github.com/rknightion/agent-history/commit/1f62b7a275db3c369d247568c51b679f189c83d8))

## [0.12.1](https://github.com/rknightion/agent-history/compare/v0.12.0...v0.12.1) (2026-11-26)


### Bug Fixes

* **loops:** hand a run to its pi executor when the planner only scouted outside the executor's window ([#148](https://github.com/rknightion/agent-history/issues/148)) ([08325cb](https://github.com/rknightion/agent-history/commit/08325cbaab6ad4f24f1f73170ace0d3ce7ffbd8d))

## [0.12.0](https://github.com/rknightion/agent-history/compare/v0.11.0...v0.12.0) (2026-11-26)


### Features

* **loop:** run protocol, run-folder runs and Claude lane returns ([#117](https://github.com/rknightion/agent-history/issues/117)) ([fa02683](https://github.com/rknightion/agent-history/commit/fa02683b6cd7b2fb9726c8e65623988212fb5d4b))
* **loops:** lane completion from lane returns, distinct lane counts, spend by role ([#146](https://github.com/rknightion/agent-history/issues/146)) ([c3796b4](https://github.com/rknightion/agent-history/commit/c3796b45d9e6f09f315c9118bbceabb2d2c198fd))
* **loop:** usage block reports root calls, context, roles and landings ([#88](https://github.com/rknightion/agent-history/issues/88)) ([92ccc45](https://github.com/rknightion/agent-history/commit/92ccc4597349b69da744b34337dfc36b26c6822b))


### Bug Fixes

* **embed:** the orphan failure prune waits for a drained backlog ([#90](https://github.com/rknightion/agent-history/issues/90)) ([4c6bb40](https://github.com/rknightion/agent-history/commit/4c6bb40f7872b522cdc136d37d42747afcbf099e))
* **loops:** link runs launched from pi to the pi root and its lanes ([#134](https://github.com/rknightion/agent-history/issues/134)) ([764fe57](https://github.com/rknightion/agent-history/commit/764fe575e8de059dc1dfedd719ff57bbc30102ee))
* **parse:** Code Mode inner calls are not model calls, and link to their REPL call ([#135](https://github.com/rknightion/agent-history/issues/135)) ([4582838](https://github.com/rknightion/agent-history/commit/4582838eb6d39379337c571120e8bbfb496bd7ac))
* **parse:** treat repl-mode, data-flow and derived-from records as known ([#133](https://github.com/rknightion/agent-history/issues/133)) ([297011c](https://github.com/rknightion/agent-history/commit/297011c4078ba52cd972b8ac68514ebc9f09e32a))
* **publish:** find the edge image by the 12-character short SHA ([#123](https://github.com/rknightion/agent-history/issues/123)) ([cbdbe91](https://github.com/rknightion/agent-history/commit/cbdbe91ce56d8cd2ac864079af622f59ba15493b))

## [0.11.0](https://github.com/rknightion/agent-history/compare/v0.10.1...v0.11.0) (2026-11-10)


### Features

* **parse:** record unparsed Claude and Codex transcript fields ([9ccecf1](https://github.com/rknightion/agent-history/commit/9ccecf144089062e56315eadf1c8bd7021579f21))


### Bug Fixes

* **alerts:** drop the loop root stalled alert ([025f4b9](https://github.com/rknightion/agent-history/commit/025f4b93202374e472c6cc17748fbcaa8ae5dcb2))
* **embed:** clear failure rows once their input embeds ([37aa734](https://github.com/rknightion/agent-history/commit/37aa7340a3ad1451e3680e50beefe8b55cd7d6da))

## [0.10.1](https://github.com/rknightion/agent-history/compare/v0.10.0...v0.10.1) (2026-11-06)


### Bug Fixes

* reconcile configured archive availability during indexing ([4abad12](https://github.com/rknightion/agent-history/commit/4abad12e357880cc67bd974ee1f0f5dbeac12e15))

## [0.10.0](https://github.com/rknightion/agent-history/compare/v0.9.6...v0.10.0) (2026-11-05)


### Features

* diagnose source tails and reduce repeated catalogue work ([3cbcb73](https://github.com/rknightion/agent-history/commit/3cbcb73f716a81014a8182b6ad6d89a66caab8c6))
* **parser:** store pi cost provenance beside the catalogue estimate ([40e31f2](https://github.com/rknightion/agent-history/commit/40e31f2db7cbc805b4d732ae14d3042035504085))

## [0.9.6](https://github.com/rknightion/agent-history/compare/v0.9.5...v0.9.6) (2026-11-03)


### Bug Fixes

* queue derived catalogue work and recognise ownership records ([4fcda77](https://github.com/rknightion/agent-history/commit/4fcda776acd76ba0e4c1348542a87588db864f65))

## [0.9.5](https://github.com/rknightion/agent-history/compare/v0.9.4...v0.9.5) (2026-11-02)


### Performance Improvements

* **load:** read a source's parser state only when it resumes ([7ebc92a](https://github.com/rknightion/agent-history/commit/7ebc92a7f85baa85b0d8996001eb68347f204382))

## [0.9.4](https://github.com/rknightion/agent-history/compare/v0.9.3...v0.9.4) (2026-11-02)


### Performance Improvements

* **journal:** sync session topics and summaries only when they change ([08f62f1](https://github.com/rknightion/agent-history/commit/08f62f1227dcb66ce057012fad6cc5ee9dede2c5))
* **loops:** write ah.loops and loop_run rows only when a value changes ([c4c8351](https://github.com/rknightion/agent-history/commit/c4c83513731aa6b5a4a90c88d2d772a2d7c46f5b))
* **metrics:** recompute heavy catalogue sections only when their tables change ([6a8ce59](https://github.com/rknightion/agent-history/commit/6a8ce59974ea2e54b18f89f1fe1ff184d80afa1a))
* **schema:** index subagent_spawn child sessions for the link pass ([977d864](https://github.com/rknightion/agent-history/commit/977d864561d899ec4a70b1917640d13e6ccfbd8e))

## [0.9.3](https://github.com/rknightion/agent-history/compare/v0.9.2...v0.9.3) (2026-11-01)


### Bug Fixes

* **codex:** recognise tool and configuration response notices ([55a118c](https://github.com/rknightion/agent-history/commit/55a118c9e9a4e3686f18d96c07dc981c0e746a51))

## [0.9.2](https://github.com/rknightion/agent-history/compare/v0.9.1...v0.9.2) (2026-10-27)


### Bug Fixes

* **parser:** recognise Claude request-capture and tools-used records ([6b4144d](https://github.com/rknightion/agent-history/commit/6b4144dc5aa75edf393dd04cbc80730e84732545))

## [0.9.1](https://github.com/rknightion/agent-history/compare/v0.9.0...v0.9.1) (2026-10-26)


### Bug Fixes

* **container:** ship timezone data for the writer runtime ([4fbe043](https://github.com/rknightion/agent-history/commit/4fbe043eaf1488d4cf95088467d2913bb234601f))

## [0.9.0](https://github.com/rknightion/agent-history/compare/v0.8.1...v0.9.0) (2026-10-25)


### Features

* **collector:** support exact repositories and explicit read branches ([0b53292](https://github.com/rknightion/agent-history/commit/0b53292b39600c943b6ca82584eef6206caaacca))
* **collector:** warn on unconfigured allowlisted loop checkouts ([96cbda5](https://github.com/rknightion/agent-history/commit/96cbda591dcb7733f0107832c4cb0b0b1b6d8095))
* **metrics:** add isolated completed-loop health observations ([b74dbdd](https://github.com/rknightion/agent-history/commit/b74dbdd44a127011733cd32c45d26b4ca42f4b74))


### Bug Fixes

* **metrics:** isolate catalogue query failures ([05924a9](https://github.com/rknightion/agent-history/commit/05924a93ae64dbcf8288b2e2b184ec6b9f6ac81a))
* **reader:** route dedicated resume hints to their own home ([e9f1954](https://github.com/rknightion/agent-history/commit/e9f1954e9c5cc4450badd74e451f790709c1585f))

## [0.8.1](https://github.com/rknightion/agent-history/compare/v0.8.0...v0.8.1) (2026-10-25)


### Bug Fixes

* **efficiency:** link pi lanes to their root in the stall gauge ([b88e221](https://github.com/rknightion/agent-history/commit/b88e2211df5602a74b03e130d95197b5bfcbfb9b))


### Performance Improvements

* **catalogue:** stop three post-pass and embed queries rescanning the catalogue ([cb09150](https://github.com/rknightion/agent-history/commit/cb09150d1ae8ff11c1e61d8501d5986a6998707e))
* **metrics:** walk the archive with scandir instead of pathlib ([a64a09e](https://github.com/rknightion/agent-history/commit/a64a09e3b0f84fd23ac369b818b83c7a4db8ac8d))

## [0.8.0](https://github.com/rknightion/agent-history/compare/v0.7.0...v0.8.0) (2026-10-22)


### Features

* **loops:** collect charter first-wave task ids and add ah.live_loop_detail ([4121780](https://github.com/rknightion/agent-history/commit/4121780ae415b41c5ecba5bdd631d08d4f5524ff))


### Bug Fixes

* **deps:** update certifi to 2026.10.19 ([546cccb](https://github.com/rknightion/agent-history/commit/546cccbce6857972166d58599db14bc32d7550df))
* **docker:** expect Python 3.15 from the Chainguard base ([fd88e8e](https://github.com/rknightion/agent-history/commit/fd88e8e7fd62abc90a1a60339f73ff5c244ce70f))

## [0.7.0](https://github.com/rknightion/agent-history/compare/v0.6.1...v0.7.0) (2026-10-19)


### Features

* **loops:** report the live tasks of each open loop through a scoped function ([6a55125](https://github.com/rknightion/agent-history/commit/6a551253ae990451941cbc01223ada67e52a6924))

## [0.6.1](https://github.com/rknightion/agent-history/compare/v0.6.0...v0.6.1) (2026-10-18)


### Bug Fixes

* **loops:** finish a v3 run whose closeout was revised by an edit ([dc622bd](https://github.com/rknightion/agent-history/commit/dc622bd3f7b5a71d604b97172d5013e45e303b43))

## [0.6.0](https://github.com/rknightion/agent-history/compare/v0.5.4...v0.6.0) (2026-10-18)


### Features

* **cli:** resolve loop by closeout path and add loop --usage ([5f68e17](https://github.com/rknightion/agent-history/commit/5f68e178fd4622400df50ac3413c196e452b1139))
* **collector:** count tasks under a closeout's Landed and Parked headings ([17efa4a](https://github.com/rknightion/agent-history/commit/17efa4ac9fb044f62ec780e862829a8d48048073))
* **loops:** take a v3 run's delivery counts from its closeout ([0329e3d](https://github.com/rknightion/agent-history/commit/0329e3d46f58ec870cec8a7d600caf48c1558af9))


### Bug Fixes

* **collector:** count only the task ID that opens a closeout entry ([9eb94be](https://github.com/rknightion/agent-history/commit/9eb94be6b5cd9dd35615c1c7f47968bc89d79d8d))
* **collector:** ignore list items inside fenced code when counting closeout entries ([e4300d0](https://github.com/rknightion/agent-history/commit/e4300d0ce6f946a89075fb211f050e9a23e4e666))

## [0.5.4](https://github.com/rknightion/agent-history/compare/v0.5.3...v0.5.4) (2026-10-18)


### Bug Fixes

* **efficiency:** stop counting resumed loop roots as stalled ([a12bd3c](https://github.com/rknightion/agent-history/commit/a12bd3cc1d44f7d4a3161ddc7ad1aa501c8969c3))

## [0.5.3](https://github.com/rknightion/agent-history/compare/v0.5.2...v0.5.3) (2026-10-17)


### Bug Fixes

* **litellm:** blame only spend-log failures on the LiteLLM source ([d73d510](https://github.com/rknightion/agent-history/commit/d73d5101350dbd456f1f56091af5f350b4984b94))
* **litellm:** keep every worker running when the LiteLLM source is unavailable ([caf5589](https://github.com/rknightion/agent-history/commit/caf558992d37d99ac61da0ee9f695f0efd763c2a))

## [0.5.2](https://github.com/rknightion/agent-history/compare/v0.5.1...v0.5.2) (2026-10-17)


### Bug Fixes

* **collect:** read git metadata, stats and trailers from one snapshot ([75e190e](https://github.com/rknightion/agent-history/commit/75e190e296fa7b8892f0f8c4aac3fe9e628e7935))

## [0.5.1](https://github.com/rknightion/agent-history/compare/v0.5.0...v0.5.1) (2026-10-16)


### Bug Fixes

* **load:** reparse pi files after a parser upgrade and keep metrics on error passes ([b20248c](https://github.com/rknightion/agent-history/commit/b20248c23dc12826eea8971de6cf9858138c56fa))

## [0.5.0](https://github.com/rknightion/agent-history/compare/v0.4.0...v0.5.0) (2026-10-16)


### Features

* **usage:** unknown instead of false-zero usage, LiteLLM spend-log fill and v3 loop counts ([90e177f](https://github.com/rknightion/agent-history/commit/90e177f26435cb76e85caed244eb3a0d7ee45753))


### Bug Fixes

* **loops:** live v3 status, owner turns and every lane return ([1ba8d36](https://github.com/rknightion/agent-history/commit/1ba8d36c4fed30395514ae44b1f19ccb1d6e5682))
* **pi:** resolve a nested child's parent session from its header path ([a057f74](https://github.com/rknightion/agent-history/commit/a057f74a1d4a65f72abcd865528ffb597d01af67))

## [0.4.0](https://github.com/rknightion/agent-history/compare/v0.3.0...v0.4.0) (2026-10-16)


### Features

* **alerts:** consolidate the archive alert rules and alert on the index poller ([17753ae](https://github.com/rknightion/agent-history/commit/17753ae4751324f5c7f700d984eb657f2333889e))
* **catalogue:** persist content-free request progress observations ([d5810e2](https://github.com/rknightion/agent-history/commit/d5810e21a2998162ba0419f18f85e96b8f432efa))
* chart catalogue call throughput and cost diagnostics ([33fdde2](https://github.com/rknightion/agent-history/commit/33fdde2e99a31c446c245b3043631b86c774b610))
* **dashboards:** generate and publish the catalogue and archive dashboards ([355b76e](https://github.com/rknightion/agent-history/commit/355b76e61241cb2ca241e531873f1264295c1044))
* drain periodic workers on SIGTERM instead of dying mid-pass ([ef9813c](https://github.com/rknightion/agent-history/commit/ef9813cb5d7b2de30bb9ecb41bac9e37c5ed3cd0))
* ingest provenance-honest pi compaction events ([136f4ce](https://github.com/rknightion/agent-history/commit/136f4ce9d240ab52cdec6dbe90b1657e68969d24))
* **loops:** accept the strict pi v3 state dialect ([7e31977](https://github.com/rknightion/agent-history/commit/7e31977cbf51e462c248b1c7146d09229e16e656))
* **loops:** classify v3 lane role families ([c7b9a77](https://github.com/rknightion/agent-history/commit/c7b9a7703e24d3a28727628a2bee4554dc8f7687))
* **loops:** count observed Task trailer lands ([58acf48](https://github.com/rknightion/agent-history/commit/58acf480aa95442940cceb50233f3bc064e89a43))
* **loops:** derive v3 identity and closeout completion ([ba15d63](https://github.com/rknightion/agent-history/commit/ba15d6307d0c1091fd72e4b737ac74720a94eb87))
* **loops:** project waiting and paused lifecycle states ([bcbc4d4](https://github.com/rknightion/agent-history/commit/bcbc4d4543de8c7cdd7d5f8ae18b69c62735f6de))
* **loops:** recognise v3 launches and retained links ([abd3e40](https://github.com/rknightion/agent-history/commit/abd3e403340e648cf9a9368bdcc92137b93da609))
* **metrics:** recognise v3 roots and explicit quiet states ([342a3b1](https://github.com/rknightion/agent-history/commit/342a3b15505e1487a15806fa9dbdcd3758793402))
* **parser:** capture recorded Claude call and turn telemetry ([6c9ca44](https://github.com/rknightion/agent-history/commit/6c9ca4464a6624e3ba510427b18f621ff9910dcc))
* **parser:** capture recorded Codex call and operation telemetry ([2eb8212](https://github.com/rknightion/agent-history/commit/2eb8212c346a276bc00c1775ffe5212e67ea929e))
* **parser:** capture validated pi telemetry and native async dispatch ([abf126b](https://github.com/rknightion/agent-history/commit/abf126b79319d779c83b72a34573510187af6794))
* **pricing:** seed Sonnet 5.5 and Haiku 5.5 list prices ([8f0d0af](https://github.com/rknightion/agent-history/commit/8f0d0af52454d45f56b9bf1161e8a71399536721))
* project live loop phases with durable guarded enrichment ([292690e](https://github.com/rknightion/agent-history/commit/292690e45fe81b3a456da4de35ad483fc360816b))
* **state:** accept optional native return artifact paths ([d6366f0](https://github.com/rknightion/agent-history/commit/d6366f0f4dea6c605a500d7643455b68d8659379))
* treat .posted closeout receipts as completion receipts ([16cffae](https://github.com/rknightion/agent-history/commit/16cffaef7597afcd78ccf192cc7f74dab2900cf6))


### Bug Fixes

* **alerts:** treat an omitted pending period as zero when verifying live rules ([25d7dba](https://github.com/rknightion/agent-history/commit/25d7dbaa28c7a41c16ecdf7d8f8719c400e1cdb1))
* **ci:** ignore empty lists and objects when verifying published dashboards ([8011f87](https://github.com/rknightion/agent-history/commit/8011f87b6a7baaefad13b1eca038d28f84df0714))
* classify complete legacy peer transport losslessly ([de5b8d2](https://github.com/rknightion/agent-history/commit/de5b8d2ab3ec8ea123f7807c691dc9cb9759f038))
* **collector:** restore caller alarm state after CLI completion ([2d46ac7](https://github.com/rknightion/agent-history/commit/2d46ac74c6cc1f40dc2eaba67e405c8813cbec42))
* consume collected root heartbeats for live phase ([9cee924](https://github.com/rknightion/agent-history/commit/9cee92414b37b2d073ad391a97eee3019080197e))
* **container:** retain the verified Python 3.14 builder and runtime pair ([7c585c6](https://github.com/rknightion/agent-history/commit/7c585c6304f625363622e96152fe1d94b9d9a203))
* **dashboards:** pin the HTTP attempt error ratio axis to 0 to 100 percent ([be27087](https://github.com/rknightion/agent-history/commit/be27087b8231037a7182b222638abf0a01a5bc24))
* **deps:** require review for Python image ABI changes ([4229d12](https://github.com/rknightion/agent-history/commit/4229d1239b94f76c2b654f2856cda9d1ab20d6a5))
* **efficiency:** count pi process waits and deadline budgets ([2bdac23](https://github.com/rknightion/agent-history/commit/2bdac23d7a03e0a20cbed30323f7bb813a4c1fe7))
* enforce nullable live phase projection shapes ([3e71425](https://github.com/rknightion/agent-history/commit/3e714254592999c7b183ef24ab4415432493ae17))
* exclude contextual parent wake notifications from human turns ([5575bfc](https://github.com/rknightion/agent-history/commit/5575bfce8307952beeceeec3bffc054210420ec9))
* **leak-scan:** allow noreply@anthropic.com in commit attribution ([71ffd9d](https://github.com/rknightion/agent-history/commit/71ffd9d5d00f7646fee92637f7c5658b0b6746bf))
* **live:** project native dispatch watches and trustworthy append receipts ([950fa5a](https://github.com/rknightion/agent-history/commit/950fa5ad09bca0e35a2ed6c0142ef931d1e54e7d))
* **loop-live:** distinguish observed activity from unproved state writers ([4db0c1d](https://github.com/rknightion/agent-history/commit/4db0c1d9a68fbd4adc7afce5bf351bb916523cfe))
* **loop-live:** report observational live phase under unscoped uncertainty ([96a10c0](https://github.com/rknightion/agent-history/commit/96a10c04468ddfa0402d9fc5e581a7c70f9e9be3))
* **loops:** count closed root tracker publications for completion ([43ec5cd](https://github.com/rknightion/agent-history/commit/43ec5cdb06542f0e1e7630ace9792cd60e3610b4))
* **loops:** project authoritative state outcomes and reject divergent snapshots ([03e1783](https://github.com/rknightion/agent-history/commit/03e178381634b7d0c3357badf8b1bcf51d95d8ab))
* **loops:** project v3 lane return status ([8d4f4de](https://github.com/rknightion/agent-history/commit/8d4f4de8d5c3bb9f6366390d85d1a9eb732102ea))
* **loops:** reject incomplete reads and unproven relaunch paths ([20e0b97](https://github.com/rknightion/agent-history/commit/20e0b9775a730ea9167d851405f83c5dc23342f6))
* **loops:** retain qualified prefix counts and invalid-copy identities ([d14c9ee](https://github.com/rknightion/agent-history/commit/d14c9ee1b1e3afa8e80f73144171b7c48a7d3ab9))
* **parser:** preserve causal Claude streaming duration lineage ([4a88b9c](https://github.com/rknightion/agent-history/commit/4a88b9c6625920400363eb4a6abed41de3a9032a))
* **pi:** prefer usable child header parent identity ([d0c1406](https://github.com/rknightion/agent-history/commit/d0c14061d1cfdc7d6a394d9c79bc7133f06cd447))
* **pi:** reconcile parent lineage and stale spawn attribution ([17924ee](https://github.com/rknightion/agent-history/commit/17924eee9d664e299a06cb5b00c921bcc0c4437c))
* **rebuild:** fence readers until complete source loading finishes ([46fff39](https://github.com/rknightion/agent-history/commit/46fff3911f8f697757e663c9731bfc948cfc513b))
* reject threaded collector calls before changing timers ([9c6b187](https://github.com/rknightion/agent-history/commit/9c6b1873d5bd98fd70c8be770740fb50fdbfc9ef))
* reserve visible output within high-effort summary guidance ([915124d](https://github.com/rknightion/agent-history/commit/915124d85654b25a1e26b0a58f8a6a69d2ef0f94))
* retain ordered hook fragments and known repeat ancestry ([c280abe](https://github.com/rknightion/agent-history/commit/c280abec96ab65c3b7e01ac7928e4147df22a45b))
* **scan:** validate linked worktree control metadata separately ([dc496e8](https://github.com/rknightion/agent-history/commit/dc496e861ae87011aeb2fb9152211fddd98ac190))
* **schema:** align telemetry memory merges and recorded summary mode ([39c6d25](https://github.com/rknightion/agent-history/commit/39c6d257f268fbe61464f04467dfddc7a5f8b735))
* **telemetry:** give every OTLP log record a severity ([5faa652](https://github.com/rknightion/agent-history/commit/5faa6526247064d944b759c7248638f7858f261c))
* tune vacuum triggers for frequently updated collector tables ([67898ed](https://github.com/rknightion/agent-history/commit/67898eda8076a36eabaffc37afb09efc2a07c744))
* use exact state close for analytical loop end fallback ([ecfeb23](https://github.com/rknightion/agent-history/commit/ecfeb23c18d19d6cfc5c613a23682de1e1872ef1))


### Documentation

* add metadata comparison queries for catalogue telemetry ([8a48f97](https://github.com/rknightion/agent-history/commit/8a48f9775604bce43f28f08fdb503ab3d0cadf4d))
* clarify recorded pi limits deadlines and dispatch timestamps ([311e6dd](https://github.com/rknightion/agent-history/commit/311e6dd216bb0a7761ae0089bd2148d02c6f0be7))
* **deps:** state the Python image compatibility review surface ([7d94ebe](https://github.com/rknightion/agent-history/commit/7d94ebe3bfe32bfb1b5fe65c47c0b303febf74a3))
* **loops:** describe v3 recognition and historical compatibility ([b11bcd7](https://github.com/rknightion/agent-history/commit/b11bcd700d6400ccfe9c94b78f8b89341e2d73e0))

## [0.3.0](https://github.com/rknightion/agent-history/compare/v0.2.0...v0.3.0) (2026-10-04)


### Features

* add GenAI client spans and histograms for embeddings requests ([68fd57b](https://github.com/rknightion/agent-history/commit/68fd57b9dd347e020f1948c2403064512d5e58f3))
* add optional content-free worker telemetry ([f872584](https://github.com/rknightion/agent-history/commit/f87258490466d6836c4148b295b39bfe1b9e84d9))
* project exact loop identity for receiver joins ([0a61376](https://github.com/rknightion/agent-history/commit/0a613764b4c2a63ecdcd62dd1b7bd4cc3a55a3bf))
* publish the legacy metric families through the OTel meter ([15204d2](https://github.com/rknightion/agent-history/commit/15204d2cddf37e1fb534e1564cc6b2f1dcdec908))


### Bug Fixes

* apply the public model allowlist to embeddings telemetry ([ecf7d97](https://github.com/rknightion/agent-history/commit/ecf7d971c45748e9c19c76ecd5eb23e170fb66fa))
* bound loop identity refresh and validate launch headers ([3aefe0b](https://github.com/rknightion/agent-history/commit/3aefe0b47e54030682d105d0ea3a2e5991c66ff9))
* fix telemetry service.name to package-chosen literals ([04b43a4](https://github.com/rknightion/agent-history/commit/04b43a4a51524ebdf01666c19d907c827728b23f))
* isolate Python application in minimal runtime image ([a96ed74](https://github.com/rknightion/agent-history/commit/a96ed7415ca0f0f6fa429975cc741bfc817c9c10))
* keep the journal read span successful on an expected skip ([5294707](https://github.com/rknightion/agent-history/commit/52947074de67c4e6fea51b6217c926e812ac7296))
* preserve ordered launch identity windows ([b944bc8](https://github.com/rknightion/agent-history/commit/b944bc832482b2e1a2d8fe57f1eb4cf821f8a00f))


### Documentation

* assign exporter span ownership and shared connection seam ([3088758](https://github.com/rknightion/agent-history/commit/3088758b788c0a1e9a6b5e6552870727435478eb))
* freeze optional OpenTelemetry design seam ([6234700](https://github.com/rknightion/agent-history/commit/62347001f0f4ed1edd84579ca24ae5be2b30b9a1))
* state that planned work is tracked off-repository ([5b7ec4a](https://github.com/rknightion/agent-history/commit/5b7ec4aac4a85246848dbadbe972d4d645112f55))

## [0.2.0](https://github.com/rknightion/agent-history/compare/v0.1.0...v0.2.0) (2026-10-02)


### Features

* expose refresh-derived live loop lifecycle ([69cccf3](https://github.com/rknightion/agent-history/commit/69cccf313276bf74d43762d224569cb3f04c8147))


### Bug Fixes

* **collector:** decide remote ownership from the parsed host and owner ([1e349cd](https://github.com/rknightion/agent-history/commit/1e349cdc29469d566a7b2e750b7b288d23c08cb6))
* **collector:** limit remote userinfo to what each transport cannot misread ([5daa7c2](https://github.com/rknightion/agent-history/commit/5daa7c23ba89a32139078d8ae7f35d671bd7e277))
* generate the fresh catalogue ledger without optional pricing ([a9d78c5](https://github.com/rknightion/agent-history/commit/a9d78c5890a8ddbd01cecc5b0c21ef3bedb9a5ca))
* **reader:** bound service resolution without overriding connection policy ([a250b11](https://github.com/rknightion/agent-history/commit/a250b112a1ce9224498609fe83c3ccd603b5d56a))
* **reader:** honour service deadlines through blocking libpq ([a6abb8b](https://github.com/rknightion/agent-history/commit/a6abb8b312b3b251c8ebb3269e6649bdf3b79ede))
* **reader:** resolve remote slugs with the collector grammar ([7c7dcd2](https://github.com/rknightion/agent-history/commit/7c7dcd293be2e08c3b912a3a2ca9cde6b69e84d0))
* **release:** update project version in uv lockfile ([1ecdb36](https://github.com/rknightion/agent-history/commit/1ecdb365e9b4de8b5244333559d2e32217342e1d))
* restore gpt-6.1-sol in the optional price seed ([094b5c9](https://github.com/rknightion/agent-history/commit/094b5c9e199d17cf12184711e529a364dab7c949))
* transfer reader service credentials over private descriptor ([8fb1936](https://github.com/rknightion/agent-history/commit/8fb1936bb5cc41bc7cf92fea6835a574a350ada2))


### Documentation

* align contributor guidance with public security gates ([75579b6](https://github.com/rknightion/agent-history/commit/75579b6e415972502e4a24d35360976fc12725a3))

## 0.1.0 (2026-10-01)


### Features

* add public security checks and release automation ([b0ac8ed](https://github.com/rknightion/agent-history/commit/b0ac8ed9f86326c3644400164a1eba7c2a07e25c))
* **efficiency:** resolve explicit pi context windows ([11c085d](https://github.com/rknightion/agent-history/commit/11c085d1f25e9191eea1850deac7595f879d1cfb))
* publish agent history catalogue and exporter ([309653f](https://github.com/rknightion/agent-history/commit/309653f17a11ed5b35ce21f7568aebec62045960))
* publish collector reader MCP and journal sync ([d380035](https://github.com/rknightion/agent-history/commit/d3800350d23eb9afd4f82db16b0c65855d32e896))
* publish reviewed native exporter parity contract ([b1b9fb3](https://github.com/rknightion/agent-history/commit/b1b9fb34d93b4e2db217a72531ab7f7873049664))


### Bug Fixes

* initialise metrics before refresh and audit private CI without SARIF ([72e3905](https://github.com/rknightion/agent-history/commit/72e3905d20fc2fb20abe82f38a0edef8ddf9b657))
* publish reviewed Claude fill and configuration diagnostics ([63aab63](https://github.com/rknightion/agent-history/commit/63aab63c2959326492a10b43cb4344bbf1345caf))
* publish reviewed counter retention and cold rebuild safeguards ([08986e4](https://github.com/rknightion/agent-history/commit/08986e408726a824ff55abc54b71c9a7910f2e08))
