# HIMA-LENS OCI Geospatial, Physics, ML & PMTiles Pipeline

End-to-end automated pipeline for **Himachal Pradesh** (`30.3°–33.3° N, 75.5°–79.1° E`) designed for high-core OCI Ubuntu 24.04 VMs (`VM.Standard.E5.Flex` / `E4.Flex`).

## Integrated Datasets (All Local HIMA-LENS Assets + Open Cloud Earth Observation)
In addition to open cloud datasets (Copernicus GLO-30 DEM, ESA WorldCover 2021 10m, ISRIC SoilGrids 250m, Geofabrik OSM, Open-Meteo/CHIRPS rainfall, and Element84 Sentinel-2 L2A 2022–2025), Stage 0 & Stage 3 automatically fuse every dataset already present in the HIMA-LENS repository:
- `data/landslides_clean.geojson` (14,190 deduplicated landslide points)
- `static/data/landslide_polygons_hp.geojson` & `landslide_polygons_mandi.geojson` (17,122 mapped landslide polygons for fractional hex intersection & ground truth)
- `data/district_boundaries.geojson` (official 12 Himachal Pradesh districts)
- `data/geotech_standards/bhukosh_geology_index.json` (934 GSI Bhukosh bedrock lithology records driving spatial SHALSTAB friction/cohesion priors)
- `data/historical_events.json` (13 benchmark catastrophes) & verified `data/community_reports.json`
- `static/data/mandi_roads.geojson` + unpacked `Mandi_data/BTech Students/*.lpkx` layers (`Mandi_lithology`, `Mandi_geomorphology`, `Mandi_LULC`, `Mandi_roads`)
- Repo technical standards PDFs (`2008 - Circular.pdf`, `Bio-engineering.pdf`) staged automatically into DDMP RAG embeddings

## Quickstart on Fresh OCI Ubuntu 24.04 VM

1. **Mount OCI Block Volume (350–500 GB) to `/mnt/data`:**
   ```bash
   lsblk
   sudo mkfs.ext4 -m 0 -F /dev/sdb
   sudo mkdir -p /mnt/data
   sudo mount /dev/sdb /mnt/data
   sudo chown -R $USER:$USER /mnt/data
   ```

2. **Clone HIMA-LENS & Provision System Dependencies:**
   ```bash
   git clone https://github.com/Manish-66/HIMA-LENS.git /mnt/data/himalens/repo
   cd /mnt/data/himalens/repo/oci_pipeline
   chmod +x env/setup_vm.sh run_all.sh
   ./env/setup_vm.sh
   ```

3. **Optional OCI GenAI Config (Stage 6):**
   ```bash
   export ENABLE_OCI_GENAI_STAGE=true   # or false to skip
   export OCI_COMPARTMENT_ID="ocid1.compartment.oc1..xxxx"
   export OCI_GENAI_ENDPOINT="https://inference.generativeai.ap-hyderabad-1.oci.oraclecloud.com"
   ```

4. **Run Mandatory Smoke Test (Mandi District Only):**
   ```bash
   ./run_all.sh --mode test
   ```

5. **Run Full Himachal Pradesh Pipeline Inside `tmux`:**
   ```bash
   tmux new -s himalens
   ./run_all.sh --mode full
   ```
