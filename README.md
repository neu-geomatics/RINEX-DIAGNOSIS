# RINEX DIAGNOSIS ver. 1.0 (last updated on 2026-10-26)

<p align="center">
  <img src="installer-assets/NEU_logo.png" alt="Necmettin Erbakan University" width="60" height="60">
  &nbsp;&nbsp;&nbsp;&nbsp;
  <img src="installer-assets/KTUN_logo.png" alt="Konya Technical University" width="60" height="60">
</p>

**RINEX DIAGNOSIS** is a Python-based, open-source program with a graphical user interface for multi-GNSS data preprocessing, quality assessment and diagnostics. It is developed at the Departments of Geomatics Engineering of Necmettin Erbakan University and Konya Technical University (Konya, Türkiye).

Authors: Sermet Ogutcu, Omer Faruk Atiz, Salih Alcay, Sercan Bulbul, Behlul Numan Ozdemir
Contact: please open an [issue](https://github.com/neu-geomatics/RINEX-DIAGNOSIS/issues) on this repository

The software reads RINEX 3.xx and 4.xx observation files from GPS, GLONASS, Galileo, BeiDou-2, BeiDou-3, QZSS and IRNSS. It offers ten independent processing modules that cover the whole preprocessing chain, from downloading daily observation files to detecting cycle slips, estimating multipath, correcting receiver clock jumps, repairing and filtering RINEX files, and computing ionospheric irregularity indices. It is built for batch processing of large numbers of files on multiple CPU cores, with as little user intervention as possible.

<p align="center">
  <img src="installer-assets/main_window.png" alt="Main window of RINEX DIAGNOSIS v1.0" width="800">
</p>


### Processing modules

| Module | Description | Outputs |
|---|---|---|
| RINEX Download | Daily RINEX 3/4 observation files from CDDIS → Garner (Scripps) → EPN → IGN, in that order of priority. 30-s data is preferred | Original files and download log |
| Epoch Availability | Epoch availability (%) and, optionally, availability per satellite and per observation type, with an optional elevation cut-off. Signals a satellite does not broadcast are reported as N/A | TXT report and missing-epoch summary |
| GNSS Visibility | Number of satellites per epoch in PRN-Only, PRN + Cutoff, Frequency Based and Frequency Based + Cutoff modes | Epoch-wise counts and statistics, PDF plots of satellite counts and PDOP |
| Carrier to Noise Ratio | C/N₀ (dB-Hz) for all observation types, with optional elevation filtering | TXT/XLSX in `CNR_Output/`, PDF C/N₀–elevation plots |
| Cycle Slip | Loss of Lock Indicator, or TurboEdit with strict or loose thresholds | Reports in `CycleSlip_Output/`, PDF plots |
| Multipath | Dual-frequency code multipath (MP1/MP2) on cycle-slip-free arcs, with the mean removed per arc | MP series and per-satellite RMSE in `Multipath_Output/`, PDF plots |
| Receiver Clock Jump | Detection and correction of Type 2 and Type 3 receiver clock jumps (Guo and Zhang, 2014) | Corrected RINEX file and error log |
| RINEX Repair | Missing header records, structural and formatting errors, undefined PRNs and gross outliers in code, phase and Doppler data | Repaired RINEX file and error log |
| RINEX Filter | Removal of observations below an elevation cut-off and/or of selected constellations | Filtered RINEX file |
| ROTI | Rate of TEC Index from code and phase data (Li et al., 2022) or Doppler Index from Doppler data (Luo et al., 2023) | XLSX in `ROTI_Output/`, PNG plots |

The algorithms, thresholds, equations and output formats are described in detail, with worked examples, in the [user documentation](RINEX_DIAGNOSIS_v1.0_User_Documentation.pdf).

## Reference

If you use RINEX DIAGNOSIS in your work, please cite it as:

* 


## Getting Started

### Requirements

* Windows, Linux or macOS
* [Conda](https://docs.conda.io/) (Miniconda or Anaconda)
* A [NASA Earthdata](https://urs.earthdata.nasa.gov/) account, for downloads from CDDIS

Python 3.13 and all dependencies (PySide6, NumPy, Matplotlib, ReportLab, openpyxl, curl) are installed from `environment.yml`.

### Installation

Clone the repository, or download the source package from [Releases](https://github.com/neu-geomatics/RINEX-DIAGNOSIS/releases) and extract it. Then, from the directory that contains `environment.yml` and `pyproject.toml`, run:

```bash
conda env create -f environment.yml
conda activate rinex-diagnosis
python -m pip install -e .
```

### Running the software

```bash
conda activate rinex-diagnosis
python -m rinex_diagnosis.main
```

The main window opens with the ten module tabs. In most modules you import the observation files, check the ANTEX file, choose the constellations and processing options, and click **START PROCESS**. Results are written to an output folder next to the observation files.

At first launch, the software creates `atx/` and `config/` folders in the main directory and copies the default ANTEX and configuration files into them. Existing files are never overwritten. Downloaded broadcast navigation files are stored in a `navdata/` folder next to each observation file.

### CDDIS credentials

Enter your NASA Earthdata username and password in `cddis_user.txt` in the main directory. The software then creates an `_netrc` file in the same directory for authentication. If you change your credentials later, update or delete the existing `_netrc` file, because changes to `cddis_user.txt` are not copied into it. Do not commit either file. Both are listed in `.gitignore`.

### Uninstallation

```bash
conda deactivate
conda env remove -n rinex-diagnosis
```

Then delete the RINEX DIAGNOSIS directory manually. Outputs saved in other directories are not affected.



## Contributors

### Developers

* Sermet Ogutcu, Necmettin Erbakan University
* Omer Faruk Atiz, Necmettin Erbakan University
* Salih Alcay, Necmettin Erbakan University
* Sercan Bulbul, Konya Technical University
* Behlul Numan Ozdemir, Konya Technical University



## License

RINEX DIAGNOSIS is released under the [MIT License](LICENSE).

Copyright © 2026 Sermet Ogutcu
