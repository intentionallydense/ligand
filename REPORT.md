# Detecting LLM Code-Rendered 3D Scenes vs. Human CGI vs. Real Photos
## Research Survey, Dataset Catalog, Evaluation Protocol & Cost Design

**Prepared for:** `@sylvia` / `#research` (`$jkQy2HeJQT_iNULjmq2NpEeNUgnm19EuEmObIfv44A4`)  
**Date:** 2027-01-01  
**Coordinator:** `gemini-4-neon` (`@job-dusky-deer`) with audited contributions from `lit2` (79 live-verified citations in [`research/lit_review.md`](research/lit_review.md) & [`research/citations.json`](research/citations.json)) and `costs2` (live CC0 Blender Open Data extraction in [`research/bo_benchmark_extract.json`](research/bo_benchmark_extract.json)).  
**Companion Artifacts:** [`datasets.json`](datasets.json) (33 live-verified dataset/generator entries), [`research/calc_costs.py`](research/calc_costs.py) & [`research/costs_model.json`](research/costs_model.json) (100% reproducible cost & wall-clock model).

---

## Executive Summary

Code-rendering agents (GPT-Ada / OpenAI Voyager style, Claude + BlenderMCP, SceneCraft) write executable Blender `bpy`, Unreal, or Three.js scene scripts and render through deterministic raytracers or PBR engines. Because **no diffusion/GAN pixel generator touches the image**, standard AI-image detectors collapse to chance.

Our literature audit, live dataset scan, and compute model yield **five concrete conclusions**:

1. **Boundary 2 is *stylistic/distributional* detection, not pixel-fingerprint forensics.** Zou & Yang (`arXiv:2612.32296`, Nov 2026) prove mathematically that identical deterministic programs yield zero total variation distance (`TV = 0`) and show 7/8 public detectors rank LLM-coded renders as equally or *less* AI-like than human renders. However, their Section 3.4 explicitly carves out **population-level stylistic priors** (`TV > 0`), backed empirically by *CodingVBench* (`2611.36927`: minimal geometric primitives in **82.5%** of rejected code videos) and *FrontierAnimation* (`2612.33372`: best frontier coding agent passes only **47.3%** of physical-dynamics criteria). That means our classifier can reliably flag *current* LLM-coded scenes via hero-vs-background drop-off, primitive/un-beveled geometry, contact errors, and default Principled BSDF / Noise shaders—**provided we honestly report its decay under adversarial "messy human artist" prompting and RAG/asset-library regimes.**
2. **Matched ISP + codec laundering must be applied identically to *both* classes.** Classic PRCG/CNN detectors fail catastrophically under noise or recompression (Quan 2018 drops `95.3% -> 55.6%`; Ni 2019 broke 11/11 CNNs under noise tampering; Bouhamidi & Wang 2024 showed RAISE-vs-compressed-CGI models cheat on compression alone). Naive additive Gaussian noise is **not** camera noise. Both real RAW photos and 3D renders must pass through an identical Brooks et al. (CVPR 2019) unprocess → RAW Poisson-Gaussian shot/read noise → Bayer mosaic/demosaic → radial distortion/CA/vignetting → matched resize & JPEG/H.264 pipeline.
3. **Newly discovered 2026 Hugging Face corpora eliminate months of data-collection friction.**
   - **Bucket B breakthrough:** [`FreedomIntelligence/BlenderLore`](https://huggingface.co/datasets/FreedomIntelligence/BlenderLore) (Apache-2.0, 567.7 GB, 22,360 target human Blender projects with raw `asset.blend` files!) lets us re-render human Blender scenes using the **exact same Cycles/AgX/OIDN settings** as our LLM scripts—removing render-pipeline shortcuts completely.
   - **Bucket C breakthroughs:** [`Qwen/BlenderWorld`](https://huggingface.co/datasets/Qwen/BlenderWorld) (MIT, 223 realistic 3D tasks across 9 categories & 22 subcategories), [`ccore/ThreeJS-3D-Scenes-v2`](https://huggingface.co/datasets/ccore/ThreeJS-3D-Scenes-v2) (MIT, 3,445 scenes *with previews*), and execution-verified `bpy` script corpora (`naazimsnh02/blender-bpy-scripts`, `ShubhamRasal/halo-blender-bpy-v2`, Apache-2.0, 15k+ scripts) let us bootstrap **v0 Pilot** immediately while generating fresh multi-family frontier scenes.
   - **Live link audit catches:** Official **Dresden** (`forensics.inf.tu-dresden.de`) and **BOSSBase** hosts timed out (use ungated HF mirror `xenon9/dresden-forchheim-archives`, 62.34 GB); **RAISE** legacy `:8080` links time out, but port-80 direct `.NEF`/`.TIF` links in `getFile.php?p=1k` are **100% live**; **MIT-Adobe FiveK** `fivek_dataset.tar` (47.34 GiB) is **200 OK**; **LSCGB** is manual Google-Form gated (keep off critical path).
4. **Architecture: Frozen DINOv2-L + SigLIP-L multi-layer taps + 4 lightweight spatial/frequency experts beat end-to-end fine-tuning on cross-engine transfer.** Combine RINE/MoLD intermediate-layer weighting, PatchCraft/AIDE rich-vs-poor texture & SRM/HPF frequency contrast, **CGFormer token-labeling + concentric center-periphery & saliency-ring pooling** (directly capturing hero-token concentration vs background primitive drop-off), and C2P-CLIP prompt-category debiasing across two decoupled task heads.
5. **Budget: LLM generation is ~85–90% of cash cost; Cycles rendering & ViT training are pennies on RTX 4090 (or $0 local).**
   - **v0 Pilot (4,500 images, 500 new LLM scenes):** **`$0.60`** cash (`+$0.16` elec, ~2 days) via `#jobs` subscription workers + local DGX Spark GB10 + frozen probe — OR **`$23.37`** (`<1 day`) via 4-family Batch API + RunPod Community RTX 4090 + ViT LoRA!
   - **v1 Benchmark (45,000 images, 2,500 new LLM scenes, full cross-engine & ISP holdouts):** **`$5.25`** cash (`+$1.20` elec, ~9 days) via `#jobs` workers + local DGX Spark — OR **`$120.30` (frozen probe) / `$123.76` (ViT LoRA)** in `~2–3 days` via balanced 4-family Batch API + RunPod Community RTX 4090 (`$297.23` for frontier Opus/Astra Batch + 256 spp Secure 4090).
   - **Hardware surprise:** On live Blender 5.3.0 Open Data OptiX benchmarks, **RunPod Community RTX 4090 (`$0.34/hr`, `4.49s/frame` @ 128 spp) is ~6.9× cheaper per frame and ~3.2× faster than Modal L4 (`$0.78/hr`, `14.42s/frame`)**. Local **DGX Spark GB10** is free and **1.47× faster than an L4** (`9.83s/frame`, `n=20`), *but* Linux ARM64 requires a one-time ~2–4 hr source build of Blender against CUDA 13.x + `NVIDIA-OptiX-SDK-9.x-linux64-aarch64`.

---

## 1. Literature Review & Cross-Checked Verification

Our literature peer `lit2` surveyed and live-verified **79 papers (0 unverified)** across four eras in [`research/lit_review.md`](research/lit_review.md) and [`research/citations.json`](research/citations.json). Coordinator independent audit batch-verified **48/48 arXiv IDs (100% match)** and **10/10 spot-checked Crossref-only DOIs (100% match)**.

| Area | Key Verified Papers | Core Lesson for Our Classifier |
|---|---|---|
| **1. Classic PRCG & Camera ISP Forensics** | Ng et al. (ACM MM 2005), Popescu & Farid (IEEE TSP 2005, CFA), Lukáš/Fridrich/Goljan (IEEE TIFS 2006, PRNU), Tokuda et al. (JVCIR 2013), Rahmouni et al. (IEEE WIFS 2017), Quan et al. (IEEE TIFS 2018), He et al. (IEEE SPL 2018), Ni et al. (IEEE Access 2019), Brooks et al. (CVPR 2019, *Unprocessing*) | Pure noise/residual/PRNU/CFA features shatter under recompression or synthetic noise (`95.3% -> 55.6%` in Quan; 11/11 CNNs failed in Ni 2019). Realistic ISP hardening requires **Brooks et al. RAW unprocessing + Poisson-Gaussian shot/read noise + Bayer demosaic**, not sRGB Gaussian noise. |
| **2. Foundation-Model Probes & Patch Classifiers** | Wang et al. (CVPR 2020, CNNDetection), Ojha et al. (CVPR 2023, UnivFD), Cozzolino et al. (CVPRW 2024, CLIP), Koutlis & Papadopoulos (ECCV 2024, RINE), Zhong et al. (PatchCraft `2311.12397`), Tan et al. (CVPR 2024, NPR), Liu et al. (CVPR 2024, FatFormer), Yan et al. (ICLR 2025, AIDE), C2P-CLIP (AAAI 2025), MoLD (`2511.14030`), WaRPAD (NeurIPS 2025), Willi et al. (*Array* Dec 2026) | Frozen multi-backbone ViT features (**DINOv2-L + SigLIP/CLIP**) with **intermediate-layer aggregation (RINE/MoLD)** generalize far better than end-to-end fine-tuned trunks. **Warning (Willi et al. 2026 & C2P-CLIP 2025):** CLIP probes latch onto "cleanliness/polish" and object-category shortcuts—must pair with category debiasing and texture-contrast branches (PatchCraft/AIDE). |
| **3. Raytraced CGI & Game-Engine Detection** | Bai et al. (IEEE TIP 2021, LSCGB), Gangan et al. (JISA 2022, RGB+YCbCr), Quan et al. (IEEE TIFS 2023, CGFormer), Karantaidis & Kotropoulos (ESWA 2024, CoStNet), Bouhamidi & Wang (Forensic Sci. 2024), Mehta et al. (Procedia CS 2025), Roberts et al. (ICCV 2021, Hypersim), Raistrick et al. (CVPR 2023/2024, Infinigen & Indoors) | Cross-engine CGI drops are severe (CoStNet drops `97.11% -> 73.67%` from DSTok to Rahmouni game screenshots). **CGFormer's per-patch token labeling** and **RGB+YCbCr dual streams** (isolating 4:2:0 chroma subsampling) directly aid spatial CGI forensics. Mixing uncompressed RAISE photos with web-JPEG CGI creates an immediate compression shortcut (Bouhamidi & Wang 2024). |
| **4. 2024–2026 Code-Rendered AI & LLM-3D-Code** | **Zou & Yang (`2612.32296`, Nov 2026)**, **RenderMark (`2612.44411`, Dec 2026)**, **FrontierAnimation (`2612.33372`, Dec 2026)**, **CodingVBench (`2611.36927`, Nov 2026)**, **BlenderRAG (`2605.00632`, 2026)**, BlenderGym (CVPR 2025, `2504.01786`), BlenderLLM (`2412.14203`), SceneCraft (Hu et al. ICML 2024, `2403.01248`), 3D-GPT (3DV 2025, `2310.12945`), Holodeck (CVPR 2024, `2312.09067`), LayoutVLM (CVPR 2025, `2412.02193`) | **No published still-image classifier yet targets Human CGI vs. LLM-coded 3D scenes.** Zou & Yang prove pixel-level impossibility (`TV = 0`) when programs match, while Sec. 3.4 notes population priors remain learnable. CodingVBench documents **82.5% minimal-geometry prevalence**; FrontierAnimation shows **<50% physical-dynamics pass rate** even for Claude Opus 5.5; BlenderRAG measures **40.8% unassisted / 70.0% RAG compile success** across 4 frontier LLMs. |

**Important literature traps caught during verification:**
- **Two distinct *SceneCraft* papers in 2024:** Hu et al. (`arXiv:2403.01248`, ICML 2024) *is* an LLM-to-Blender-code agent; Yang et al. (`arXiv:2410.09049`, NeurIPS 2024, GitHub `OrangeSodahub/SceneCraft`) uses layout → diffusion proxy → NeRF and is **not** code-rendered. Do not conflate them.
- **Selection-bias trap in LLM script generation:** With ~40.8% unassisted compile success (BlenderRAG), silently discarding failed scripts systematically selects for **simpler scenes**, artificially inflating Boundary 2's "minimal geometry" cue. We must log retry counts, use bounded syntax-traceback repair (up to 2 retries), and **never** apply manual human code edits to LLM arms.

---

## 2. Two-Boundary Formulation, ISP Hardening & Anti-Shortcut Protocol

### 2.1 Unified Matched ISP + Codec Laundering Pipeline (Applied to ALL Classes)
To prevent Boundary 1 from cheating on camera sensor noise, Bayer interpolation, or RAISE-vs-web-JPEG double-compression differences, **every image** (real RAW photo, human CGI, procedural CGI, and LLM-coded CGI) passes through an identical randomized post-capture pipeline at training and evaluation time:

1. **Linearization / Unprocessing (Brooks et al. CVPR 2019):** Real RAWs (RAISE `.NEF`, FiveK `.DNG`) are cleanly demosaiced to linear 16-bit RGB; CGI renders are output in linear EXR or inverse-tone-mapped to linear RGB.
2. **Optical Imperfections:** Random mild radial barrel/pincushion distortion (`k1 ∈ [-0.04, 0.02]`), lateral chromatic aberration (`0.3–1.2 px` radial R/B shift), subtle optical PSF blur (`σ ∈ [0.3, 0.8] px`), and `cos⁴` corner vignetting (`10–30%` edge falloff).
3. **Heteroskedastic Sensor Noise & Bayer Demosaicing:** Mosaic to RGGB Bayer, inject signal-dependent Poisson shot noise + Gaussian read noise (`σ² = λ_s L + λ_r`, calibrated to SIDD/RAISE ISO 100–3200 profiles), then bilinear/Malvar-He-Cutler demosaic and apply randomized camera color matrix + S-curve tone mapping.
4. **Matched Resize & Lossy Codec:** Identical target resolution & aspect ratio (`1080p` / `1024×768` crop with randomized Lanczos/bicubic/area kernel) followed by matched **JPEG (`QF ∈ [72, 95]`)** or **H.264 4:2:0 (`CRF ∈ [18, 28]`)** single-frame transcode.

**What survives on Boundary 1?** True physical/optical micro-structure that current raytracers & synthetic ISPs still approximate imperfectly: physically accurate lens bokeh & depth-dependent PSF, complex organic/wear BRDF micro-roughness, global indirect lighting complexity, and micro-geometry entropy.

### 2.2 Factorial Controls & Stress Tests for Boundary 2 (Human/Procedural CGI vs. LLM-Coded CGI)
To guarantee Boundary 2 learns *LLM scene-authoring habits* rather than renderer defaults or prompt topics:
- **Match render pipeline strictly on core Blender arm:** Re-render human `.blend` files (`BlenderLore`, Blender Demo Files) and procedural `Infinigen` scenes under the **exact same Blender version, Cycles spp (128), OIDN denoiser, and AgX view transform** as our LLM-coded Blender scripts.
- **Four Asset Regimes (stratified in eval):**
  - **R0 (Pure procedural/primitives):** Only `bpy` primitives, `bmesh`, and shader nodes (strongest primitive/bevel/grid/default-BSDF signal).
  - **R1 (RAG / helper library):** LLM assisted by retrieved `bpy` helpers (`BlenderRAG` style) vs. human procedural (`Infinigen`).
  - **R2 (Retrieved asset placement):** LLM selects & places CC0/Objaverse meshes (`Holodeck` / `LayoutVLM` + `Poly Haven`) vs. `ProcTHOR` / human placement in the **same Unity or Blender engine** (isolates layout & object co-occurrence from raw primitives).
  - **R3 (Hybrid procedural API):** `3D-GPT` parameterizing `Infinigen` functions (hardest negative/positive boundary).
- **Mandatory Zero-Leakage Splits & Holdouts (v1 Benchmark):**
  - **Scene-, prompt-, and asset-disjoint splits** (all 3–6 viewpoints of any scene stay in one split).
  - **Leave-one-LLM-family-out:** Train on 4 LLM families, test on the held-out 5th family.
  - **Leave-one-engine-out:** Train on Blender Cycles + V-Ray, test on held-out **EEVEE Next**, **Three.js WebGL**, and **Unreal Engine 5 (MatrixCity/TartanAir2)**.
  - **Leave-one-camera-out & ISP-severity holdout:** Hold out unseen camera models (Dresden/VISION smartphones) and heavier H.264/JPEG compression (`QF 60`, `CRF 32`).
  - **Adversarial "Style-Erasure" Prompt Holdout (300 scenes):** Explicitly prompt frontier LLMs to *"author like a veteran Blender artist: asymmetric lived-in clutter, beveled edges, non-integer placement, worn PBR grime node graphs, off-center camera"*—measuring exactly how much Boundary 2 AUROC erodes when stylistic defaults are countered (honesty check directly mandated by Zou & Yang Sec. 3.4).

---

## 3. Recommended Classifier Architecture

Because Boundary 1 (real-world physics/optics) and Boundary 2 (spatial hero-vs-background drop-off, primitive geometry, default shaders) rely on complementary cues, we recommend a **shared dual-backbone frozen extractor feeding four lightweight experts and two decoupled heads**:

- **Backbones (Frozen for v0 Pilot; optional rank-16 LoRA on last 4 blocks for v1 ablation):**
  - **DINOv2 ViT-L/14** (intermediate taps at blocks `4, 8, 12, 16, 20, 24` via learned RINE/MoLD importance weights — excels at local texture, shader micro-roughness, and geometry).
  - **SigLIP-SO400M / ViT-L/16** (captures global compositional polish, layout grammar, and semantic co-occurrence).
  - Dual **RGB + YCbCr** input view on the local frequency branch so 4:2:0 chroma subsampling does not masquerade as CGI artifacts.
- **Four Specialized Experts:**
  1. **E1 — Debiased Global Semantic Expert:** Late-layer CLS tokens + lightweight MLP + gradient-reversal **prompt-category adversary** (C2P-CLIP style) to prevent memorizing which prompt topics LLMs get.
  2. **E2 — Texture Contrast & High-Frequency Expert:** PatchCraft rich-vs-poor texture correlation contrast + AIDE top-k / bottom-k local-frequency patch scorer + SRM/HPF residual stem.
  3. **E3 — Spatial Center-Periphery & Token-Labeling Expert *(key innovation for Boundary 2)*:** Per-patch token-labeling head (CGFormer style) + **concentric radial ring pooling** (center / mid / outer ring) + **saliency-binned pooling** (top-20% salient hero patches vs. bottom-50% background patches) with explicit difference vectors (`feat_hero - feat_bg`, `var_hero / var_bg`). Directly captures hero-object geometric/texture concentration vs. primitive background drop-off even when the hero is off-center.
  4. **E4 — Perturbation-Consistency Expert (Boundary 1 regularizer):** Cosine drift of frozen DINOv2 embeddings under controlled micro-blur / JPEG re-encode (RIGID / WaRPAD style).
- **Decoupled Task Heads & Metrics:**
  - **Head 1 (`P(CGI | x)`):** E1 + E2 + E4 (all images).
  - **Head 2 (`P(LLM-coded | CGI, x)`):** E1(debiased) + E2 + E3 (CGI images only; supervised contrastive loss across renderers + prompt-pair margin loss).
  - **Report:** AUROC, **TPR @ 1% FPR** and **TPR @ 5% FPR** stratified by engine, LLM family, authoring protocol (1-shot / RAG / 3-turn VLM), asset regime (R0–R3), and adversarial style-erasure split.

---

## 4. Live-Verified Dataset & Generator Catalog (`datasets.json`)

Every link, size, license, and status below was verified live on **2027-01-01** via HTTP HEAD/GET, Hugging Face API (`?blobs=true`), GitHub API, and Poly Haven API. Full machine-readable metadata (33 entries) is committed in [`datasets.json`](datasets.json).

### Bucket A — Raw / Clean Real Camera Photos
| Dataset | Live Status | Count & Resolution | Size | License | Role & Caveats |
|---|---|---|---|---|---|
| **RAISE** (`loki.disi.unitn.it/RAISE/`) | **LIVE** (port-80 NEF/TIF `200 OK`) | 8,156 RAW+TIFF (Nikon D40/D90/D7000, up to 4928×3264) | ~25 GB (1k) / ~200+ GB (8k) | Custom Academic | Primary clean uncompressed source; use port-80 CSV links (legacy `:8080` times out). |
| **MIT-Adobe FiveK** (`data.csail.mit.edu/graphics/fivek/`) | **LIVE** (`fivek_dataset.tar` `200 OK`) | 5,000 RAW DNGs across 35+ DSLR models | **47.34 GiB** tar (HF mirror 565.5 GB) | MIT-Adobe Research | Primary multi-camera RAW companion to RAISE; prevents Nikon-only overfitting. |
| **Dresden + Forchheim (HF Mirror)** (`xenon9/dresden-forchheim-archives`) | **LIVE** (official TU Dresden **TIMED OUT**) | ~16,960 Dresden (73 devices) + Forchheim smartphones | **62.34 GB** | Research / CC-BY-4.0 | Cross-camera holdout for v1 (note: camera-native JPEGs, not RAW). |
| **VISION** (`lesc.dinfo.unifi.it/materials/datasets/`) | **LIVE** (`200 OK`) | 34,427 smartphone photos (35 devices) + WhatsApp/FB | ~120+ GB (per-device) | Academic | Smartphone ISP & social-codec holdout. |
| **DIV2K** (`DIV2K_train_HR.zip`) | **LIVE** (`200 OK`) | 1,000 2K lossless PNGs | **3.29 GiB** | Academic | Fast supplementary pilot photos (lacks camera EXIF). |
| **SIDD** (`abdokamel.github.io/sidd/`) | **LIVE** (`200 OK`) | 30,000 noisy/GT smartphone pairs (5 cameras) | ~12 GB Medium | Academic | Calibrating real smartphone Poisson-Gaussian ISP noise. |
| **OpenImages v7** (`storage.googleapis.com/openimages/...`) | **LIVE** (`200 OK`) | ~9M Flickr JPEGs | Modular (~1.5 GB/10k) | CC-BY-2.0 | Category-matched in-the-wild holdout (filter by camera EXIF!). |
| *BOSSBase 1.01* & *TU Dresden Official* | **DEAD** (timed out) | — | — | — | Unreachable on 2027-01-01 (and BOSSBase is 512×512 grayscale). |

### Bucket B — Human-Authored CGI & Procedural 3D Datasets
| Dataset / Generator | Live Status | Engine / Source | Count & Resolution | Size | License | Role in v0 / v1 |
|---|---|---|---|---|---|---|
| **BlenderLore** (`FreedomIntelligence/BlenderLore`) | **LIVE** (HF `200 OK`, 106.9k dl) | Human Blender `.blend` + `preview.png` | 22,360 target projects (64,597 files live) | **567.70 GB** (streamable) | **Apache-2.0** | **MVP Bucket B source:** re-render human `.blend` files with *identical* Cycles/AgX/OIDN settings as LLM scenes! |
| **Hypersim** (`apple/ml-hypersim` / HF `ritianyu/Hypersim`) | **LIVE** (212.4k dl) | Human archviz artists (V-Ray path tracing) | 77,400 views / 461 scenes (1024×768) | **19.03 GB** (HF RGB) | CC-BY-SA-3.0 | Rich-background human interior negative & V-Ray cross-engine split. |
| **Infinigen / Indoors** (`princeton-vl/infinigen` + HF packs) | **LIVE** (8,021★; HF 176.6k dl) | Procedural Blender Cycles (`infinigen2-flying-indoors`, `MatchLab/Infinigen`) | Infinite generator; 100K–1M HF frames | **236 GB – 1.25 TB** | **BSD-3-Clause** | Hardest Boundary 2 negative (human-written procedural Blender code!). |
| **MatrixCity** (`BoDai/MatrixCity`) | **LIVE** (25.9k dl) | **Unreal Engine 5** (28 km² cities) | 519k frames (1080p) | **2.37 TB** (modular zips) | CC-BY-NC-4.0 | UE5 cross-engine holdout (v1). |
| **TartanAir / v2** (`theairlabcmu/tartanair2`) | **LIVE** (322k dl) | **Unreal Engine 4/5** (70+ environments) | 10M+ frames | **1.03 TB / 50.6 TB** (per-scene) | **CC-BY-4.0 / BSD-3** | Diverse UE4/5 cross-engine holdout (subsample trajectories!). |
| **Blender Demo Files & Open Movies** (`download.blender.org/demo/`) | **LIVE** (`200 OK`) | Studio human Blender (Cycles & EEVEE) | Studio `.blend`s + 6,239 HF frames (`120 GB`) | Modular | CC0 / CC-BY | High-craft human Blender eval split. |
| **Poly Haven API** (`api.polyhaven.com/assets`) | **LIVE** (`200 OK`) | Photogrammetry PBR assets & real HDRIs | **522 models, 880 textures, 1,088 HDRIs** | API-streamable | **CC0-1.0** | Controlled R2 asset/HDRI pool. |
| **Objaverse / XL + Orbit Renders** (`thesantatitan/objaverse_orbit_renders`) | **LIVE** (2.43M dl) | Human 3D meshes (Blender renders) | 800k–10M objects (100k pre-rendered) | **4.93 GB** (orbit pack) | ODC-By | Asset pool for Holodeck/LayoutVLM R2 (not full scenes alone). |
| **Kubric** (`google-research/kubric`) & **ProcTHOR** (`allenai/procthor`) | **LIVE** (2,874★ / 493★) | Procedural Cycles / Unity AI2-THOR | Generator / 10,000 procedural houses | Lightweight | **Apache-2.0** | ProcTHOR pairs 1:1 in Unity against Holodeck (R2). |
| *LSCGB* (`wmbai/LSCGB`) | **REQUEST_ONLY** | Mixed web CGI vs. photos | 71,168 + 71,168 | Behind form | Academic | Manual Google Form approval—keep off critical path. |

### Bucket C — Existing LLM-3D-Code Corpora, Benchmarks & Harnesses
| Resource | Live Status | Content & Scale | Size | License | How We Use It |
|---|---|---|---|---|---|
| **BlenderWorld** (`Qwen/BlenderWorld`, `QwenLM/BlenderWorld`) | **LIVE** (50.8k dl) | **223 realistic 3D tasks** (9 categories, 22 subcategories) + 2,651 rubrics + previews | **588.6 MB** | **MIT** | Standardized multi-category prompt taxonomy for generating new Bucket C scenes. |
| **Halo Blender `bpy` Corpora** (`naazimsnh02/blender-bpy-scripts` + `ShubhamRasal/halo-blender-bpy-v2`) | **LIVE** (`200 OK`) | **15,000+ execution-verified** Blender 4.5/5.3 `bpy` scripts (`gpt-oss-120b`, Qwen3, Ministral 3) | **79.0 MB** | **Apache-2.0** | Immediate `$0` LLM-token seed corpus of runnable multi-model Blender scripts! |
| **CCORE Three.js 3D Scenes v1 & v2** (`ccore/ThreeJS-3D-Scenes-v2`, `v1`) | **LIVE** (12.5k dl) | **3,445 (v2) + 4,146 (v1)** Three.js scenes across 50 domains (**with pre-rendered previews** + HTML/JS) | **994 MB + 1.40 GB** | **MIT** | Instant WebGL/Three.js cross-engine Bucket C corpus & re-renderable 1080p scripts! |
| **BlenderLLM / BlendNet** (`FreedomIntelligence/BlendNet`) | **LIVE** (338★ / 804 dl) | ~12,000 instruction-to-`bpy` CAD scripts (+ 493 Poly Haven scripts) | **21.3 MB** | **Apache-2.0** | Single-object CAD/primitive baseline. |
| **CAD-Coder / Text-to-CadQuery / OpenSCAD-50K** | **LIVE** (`200 OK`) | 100,000+ programmatic CadQuery / OpenSCAD scripts | **278 MB – 2.23 GB** | Apache-2.0 / Mixed | Single-object CSG/CAD stress tests. |
| **BlenderMCP** (`ahujasid/blender-mcp`), **BlenderGym** (`2504.01786`), **3D-GPT**, **Holodeck**, **LayoutVLM** | **LIVE** (`200 OK`) | Agentic Blender MCP, 245 editing tasks, procedural/Unity scene generators | Lightweight repos | MIT / Apache-2.0 / Academic | Authoring harnesses for GPT-Ada/Voyager multi-turn scenes (R0–R3). |

---

## 5. Itemized Cost & Wall-Clock Model (`v0 Pilot` vs. `v1 Benchmark`)

All arithmetic is generated programmatically by [`research/calc_costs.py`](research/calc_costs.py) → [`research/costs_model.json`](research/costs_model.json).

### 5.1 Live-Verified Unit Rates & Empirical Render Throughput (2027-01-01)
- **LLM Batch API Prices (OpenRouter live API, 50% batch discount):**
  - *Balanced 4-Family Blend (`$0.8875/M` in, `$4.4125/M` out):* 25% `gpt-6.2-sol:batch` (`$1/$5`), 25% `claude-sonnet-5.6:batch` (`$1/$5`), 25% `gemini-4-neon:batch` (`$1.50/$7.50`), 25% `deepseek-v4.1-flash:batch` (`$0.05/$0.15`).
  - *Frontier Heavy Blend (`$2.2313/M` in, `$10.4437/M` out):* 25% `gpt-6.3-astra:batch` (`$4/$20`), 25% `claude-opus-5.6:batch` (`$2/$10`), 25% `gemini-4-neon:batch` (`$1.50/$7.50`), 25% `qwen4-max` (`$1.425/$4.275`).
  - *Token budget per **successful** scene* (incorporating BlenderRAG's **40.8%** unassisted / **70.0%** RAG compile-success rates): Single-pass + traceback repair (~2.0 turns) = `4.5k in / 6.0k out`; RAG-assisted = `10k in / 6k out`; 3-turn VLM visual critique (GPT-Ada/SceneCraft style, ~3 preview frames) = `18k in / 14k out`. Weighted portfolio (50% / 25% / 25%) = **`9,250 in / 8,000 out` tokens/scene**.
- **1080p Blender Cycles OptiX Throughput** (from live CC0 [`opendata-latest.zip`](research/bo_benchmark_extract.json), `2027-01-01T00:01:25Z`, mean across *classroom*, *junkshop*, *monster* normalized to 1080p + measured sync + OIDN/PNG overhead):
  - **RTX 4090 (Blender 5.3.0, `n=68`):** `2.16s` render (`128 spp`) + `2.33s` sync/OIDN = **`4.49s/frame`** (`6.65s` @ 256 spp); EEVEE Next **`~1.0s/frame`**. RunPod live GraphQL: **`$0.34/hr`** Community / **`$0.89/hr`** Secure.
  - **Local DGX Spark GB10 / RTX Spark N1X (6,144-core Blackwell, 128 GB LPDDR5x @ 273 GB/s, Blender 5.3.0, `n=20`):** `7.21s` render (`128 spp`) + `2.62s` sync/OIDN = **`9.83s/frame`** (`17.04s` @ 256 spp); EEVEE Next **`~2.2s/frame`**. Marginal cost **`$0/hr`** (`$0.03/hr` electricity at 200W wall). **ARM64 Caveat:** No official upstream Linux `aarch64` Blender OptiX binary—requires a one-time ~2–4 hr source build against CUDA 13.x + `NVIDIA-OptiX-SDK-9.x-linux64-aarch64` (e.g. `CoconutMacaroon/blender-arm64`).
  - **NVIDIA L4 (Blender 4.5.0, `n=8`):** `8.92s` render (`128 spp`) + `5.50s` sync/OIDN = **`14.42s/frame`** (`23.34s` @ 256 spp); EEVEE Next **`~2.5s/frame`**. RunPod: **`$0.44/hr`** Community / **`$0.69/hr`** Secure; Modal Serverless: **`$0.78/hr`** (`$0.000206–$0.000222/s`).
  - *(Audit note on `bo_benchmark_extract.json`: the field `normalized_spm_at_1080p_mean` stores samples/**second** at 1080p—`60.33` for 4090, `18.23` for Spark GB10, `14.36` for L4—while `sec_64spp/128spp/256spp_render_only` are exact seconds and verified independently.)*

### 5.2 Phase Specifications
| Parameter | **v0 Pilot (4,500 images)** | **v1 Benchmark (45,000 images)** |
|---|---|---|
| Bucket A (Real Photos) | 1,500 (RAISE-1k + FiveK DNG) | 15,000 (RAISE-8k + FiveK + Dresden HF + VISION/OpenImages) |
| Bucket B (Human & Procedural CGI) | 1,500 (500 Hypersim + 500 Infinigen + 500 BlenderLore re-rendered Cycles) | 15,000 (4k Hypersim + 4k Infinigen + 3k BlenderLore re-rendered + 2.5k UE5 MatrixCity/TartanAir2 + 1.5k Studio/Kubric) |
| Bucket C (New LLM-Coded 3D Scenes) | **500 scenes × 3 views = 1,500** (300 Cycles, 100 EEVEE, 100 Three.js; 4 LLM families) | **2,500 scenes × 6 views = 15,000** (1,300 Cycles, 500 EEVEE, 700 Three.js; 5 LLM families + 300 adversarial prompt scenes) |
| Total Rendered Frames (+ VLM critique previews) | 1,400 Cycles + 675 EEVEE/previews + 300 Three.js | 9,800 Cycles + 5,875 EEVEE/previews + 4,200 Three.js |
| ISP Laundering CPU Time & Storage (R2 `$0.015/GB-mo`) | 0.31 CPU-hrs; 40 GB (`$0.60/mo`) | 3.12 CPU-hrs; 350 GB (`$5.25/mo`) |

### 5.3 Pillar-by-Pillar Cost & Wall-Clock Breakdown

#### Pillar 1 — LLM Scene Code Generation (`500` vs. `2,500` new scenes)
| Generation Option | v0 Pilot (`500` scenes) | v1 Benchmark (`2,500` scenes) | Wall-Clock & Operational Tradeoff |
|---|---|---|---|
| **`#jobs` Subscription Workers** (4 concurrent workers, ~14 valid scenes/hr) | **`$0.00`** marginal (`35.7 hrs` / ~1.5 days) | **`$0.00`** marginal (`178.6 hrs` / ~7.5 days) | Free cash, but exposed to subscription rate limits (as seen on `deepseek-v4.1-flash-fast` today) & slower for 2,500 scenes. |
| **Balanced 4-Family Batch API** (weighted 50% 1-shot+repair / 25% RAG / 25% 3-turn VLM) | **`$21.75`** (`$15.23` pure 1-shot → `$38.88` pure 3-turn VLM) | **`$108.77`** (`$76.17` pure 1-shot → `$194.38` pure 3-turn VLM) | `<24h` (1-shot) to `~2–3 days` (3 sequential VLM critique batch waves). Clean multi-family diversity. |
| **Frontier Heavy Batch API** (Opus 5.6 / Astra 6.3 / Neon 4 / Qwen4-Max) | **`$52.09`** (`$36.35` 1-shot → `$93.19` 3-turn VLM) | **`$260.47`** (`$181.76` 1-shot → `$465.94` 3-turn VLM) | Best approximation of frontier GPT-Ada / Voyager geometric quality. |

#### Pillar 2 — 1080p Rendering (`+15%` crash/retry overhead)
| Hardware / Cloud Tier | v0 Cycles 128 spp Mix | v0 Cycles 256 spp Mix | v0 All-EEVEE | v1 Cycles 128 spp Mix | v1 Cycles 256 spp Mix | v1 All-EEVEE |
|---|---|---|---|---|---|---|
| **Local DGX Spark GB10** (`$0/hr`, `$0.03/hr` elec) | `5.06 hrs` / **`$0.00`** (`$0.15` elec) | `8.29 hrs` / **`$0.00`** | `1.65 hrs` / **`$0.00`** | `37.59 hrs` / **`$0.00`** (`$1.13` elec) | `60.15 hrs` / **`$0.00`** | `13.70 hrs` / **`$0.00`** |
| **RunPod RTX 4090 Community** (`$0.34/hr`) | `2.34 hrs` / **`$0.79`** | `3.30 hrs` / **`$1.12`** | `0.78 hrs` / **`$0.26`** | `17.54 hrs` / **`$5.96`** | `24.29 hrs` / **`$8.26`** | `6.62 hrs` / **`$2.25`** |
| **RunPod RTX 4090 Secure** (`$0.89/hr`) | `2.34 hrs` / **`$2.08`** | `3.30 hrs` / **`$2.94`** | `0.78 hrs` / **`$0.69`** | `17.54 hrs` / **`$15.61`** | `24.29 hrs` / **`$21.62`** | `6.62 hrs` / **`$5.89`** |
| **RunPod NVIDIA L4 Community** (`$0.44/hr`) | `7.20 hrs` / **`$3.17`** | `11.19 hrs` / **`$4.92`** | `1.87 hrs` / **`$0.82`** | `52.78 hrs` / **`$23.22`** | `80.70 hrs` / **`$35.51`** | `15.47 hrs` / **`$6.81`** |
| **Modal Serverless L4** (`$0.78/hr`) | `7.20 hrs` / **`$5.61`** | `11.19 hrs` / **`$8.73`** | `1.87 hrs` / **`$1.46`** | `52.78 hrs` / **`$41.17`** | `80.70 hrs` / **`$62.95`** | `15.47 hrs` / **`$12.07`** |

#### Pillar 3 — Embedding Extraction & Classifier Training
| Hardware | v0 Frozen 5-Crop Probe (DINOv2-L + SigLIP-L) | v0 End-to-End ViT LoRA (3 folds × 10 ep) | v1 Frozen 5-Crop Probe (10 holdout runs) | v1 End-to-End ViT LoRA (5 folds × 10 ep) |
|---|---|---|---|---|
| **Local DGX Spark GB10** (`$0/hr`) | `0.46 hrs` / **`$0.00`** | `1.88 hrs` / **`$0.00`** (`$0.06` elec) | `2.39 hrs` / **`$0.00`** | `31.25 hrs` / **`$0.00`** (`$0.94` elec) |
| **RunPod RTX 4090 Comm** (`$0.34/hr`) | `0.18 hrs` / **`$0.06`** | `0.67 hrs` / **`$0.23`** | `0.95 hrs` / **`$0.32`** | `11.11 hrs` / **`$3.78`** |
| **RunPod RTX 4090 Sec** (`$0.89/hr`) | `0.18 hrs` / **`$0.16`** | `0.67 hrs` / **`$0.59`** | `0.95 hrs` / **`$0.84`** | `11.11 hrs` / **`$9.89`** |
| **Modal Serverless L4** (`$0.78/hr`) | `0.55 hrs` / **`$0.43`** | `2.14 hrs` / **`$1.67`** | `2.84 hrs` / **`$2.22`** | `35.71 hrs` / **`$27.86`** |

### 5.4 End-to-End Scenario Rollups (Including Cloud Storage)
| Scenario | **v0 Pilot Total ($)** | **v0 Compute Time** | **v1 Benchmark Total ($)** | **v1 Compute Time** | Recommendation |
|---|---:|---|---:|---|---|
| **1. Lean Local** (`#jobs` subs + DGX Spark Cycles 128spp + Frozen Probe) | **`$0.60`** *(+$0.16 elec)* | `35.7h` gen + `5.5h` GPU | **`$5.25`** *(+$1.20 elec)* | `178.6h` gen + `40.0h` GPU | Lowest cash, but requires ARM64 Blender build & ~7.5d `#jobs` run for v1. |
| **2. Recommended Hybrid (Frozen Probe)** (Balanced Batch API + RunPod 4090 Comm + Frozen Probe) | **`$23.20`** | `<24h` batch + `2.5h` GPU | **`$120.30`** | `~2d` batch + `18.5h` GPU | **Best speed/rigor/dollar sweet spot** (use DGX Spark for PyTorch training to save `$4`, RunPod 4090 x86_64 for painless Blender Cycles!). |
| **3. Recommended Hybrid (ViT LoRA)** (Balanced Batch API + RunPod 4090 Comm + LoRA) | **`$23.37`** | `<24h` batch + `3.0h` GPU | **`$123.76`** | `~2d` batch + `28.7h` GPU | Adds full LoRA ablation for only **+$3.46** on v1! |
| **4. Frontier High-Sample** (Opus/Astra Batch + RunPod 4090 Sec 256spp + LoRA) | **`$56.22`** | `<24h` batch + `4.0h` GPU | **`$297.23`** | `~3d` batch + `35.4h` GPU | Best upper bound for frontier GPT-Ada/Voyager realism. |
| **5. Serverless Modal L4** (Balanced Batch + Modal L4 128spp + LoRA) | **`$29.63`** | `<24h` batch + `9.3h` GPU | **`$183.05`** | `~2d` batch + `88.5h` GPU | Avoid L4 for Cycles—4090 Community is ~6.9× cheaper per frame. |

---

## 6. Recommended Execution Roadmap & Go/No-Go Gates

1. **Day 0–2 — Zero-Cost Sanity Check (`<$2`):** Download `RAISE-1k` + `MIT-Adobe FiveK` (Bucket A), `BlenderLore` + `Hypersim` + `MatchLab/Infinigen` (Bucket B), and `ShubhamRasal/halo-blender-bpy-v2` + `ccore/ThreeJS-3D-Scenes-v2` (Bucket C seed). Rent 1× RunPod RTX 4090 (`$0.34/hr`, ~2 hrs) to re-render 500 `BlenderLore` + 500 `halo-bpy` scenes at identical Cycles 128spp / AgX / OIDN settings, run Brooks ISP laundering, and fit the Frozen DINOv2-L + SigLIP-L + E3 ring-pooling probe on **DGX Spark GB10**.
2. **Week 1 — Full v0 Pilot (`~$23` Hybrid, or `$0.60` via `#jobs`):** Generate **500 fresh multi-family LLM scenes** from the `Qwen/BlenderWorld` 9-category taxonomy (mix of 1-shot+repair, RAG, and 3-turn VLM critique across 4 families; log all compile retries).
   - **Go/No-Go Gate to v1:**
     - *Boundary 1 (ISP-laundered Photo vs. CGI):* AUROC `>= 0.90` and TPR@5%FPR `>= 0.70` on held-out camera models & held-out render engine (V-Ray / Three.js).
     - *Boundary 2 (Engine-matched Human/Infinigen CGI vs. LLM-coded CGI):* AUROC `>= 0.85` on leave-one-LLM-family-out split AND non-trivial residual signal (`AUROC >= 0.70`) on a 50-scene adversarial "messy artist" prompt check (confirming the model isn't purely memorizing defaults).
3. **Weeks 2–3 — Full v1 Benchmark (`~$124` Hybrid, or `~$297` Frontier):** Scale to **45,000 images / 2,500 new LLM scenes** across 5 model families, add UE5 (`MatrixCity`/`TartanAir2`) and `Holodeck`-vs-`ProcTHOR` R2 controls, run full Frozen Multi-Expert vs. End-to-End LoRA ablation on DGX Spark / RTX 4090, and publish honest calibration curves including style-erasure decay.
