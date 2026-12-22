# <img src="tesla_unreal_exporter/assets/icon.png" alt="" width="40" align="absmiddle"> Tesla Unreal Model Exporter

[简体中文](./README.md) · **English**　｜　[License](./LICENSE)

A Windows desktop tool that saves vehicle models from the Tesla Android app as **GLB** files for Blender and Unreal Engine. Select multiple vehicles, choose paint and wheels, and optionally keep the armature and skin weights.

**Download** — For the Windows desktop build, download `tesla-unreal-export.exe` from [GitHub Releases](https://github.com/Norders-gyh/Tesla-Unreal-Model-Exporter/releases/latest). This repository contains Python source code only; it does not host compiled executables or include EXE build scripts.

**App packages** — This project does not provide Tesla APK packages or installers. If you need one, search for Tesla on [APKPure](https://apkpure.com/) and download a historical version (Tesla Android `4.63.5` or newer is required). Verify that any package comes from a lawful source and is safe to use.

![English interface with export settings on the left and a Model Y, Cybertruck and Model 3 selected on the right](docs/gui-en.png)

*The screenshot uses sample data. Switch languages in the upper right, or hover over a row to see a larger side view of that vehicle.*

## Vehicles and options

The catalog for Tesla Android `4.63.5-4961` includes **11 vehicle variants, 42 wheel sets and 20 paint colors**. Options vary by vehicle and app version.

| Model | Variants | Years and trims |
| --- | ---: | --- |
| Model Y | 4 | 2020–2024, Juniper (2025+), Standard (E41), long-wheelbase Model Y L (E80) |
| Model 3 | 2 | 2017–2023, Highland (2024+) |
| Model S / Model X | 2 each | Legacy and Palladium (2021+) |
| Cybertruck | 1 | — |

Side views help distinguish model years. They show fixed paint and wheel combinations and stay the same when you change options.

## Viewing a model in 3D

Each `.glb` contains one vehicle's meshes, materials and embedded textures. These two views show the same Model Y variant.

| Blender · Solid shading | Unreal Engine · Level preview |
| :---: | :---: |
| [![Gray Model Y in Blender](docs/blender-import.png)](docs/blender-import.png) | [![Red Model Y in Unreal Engine](docs/unreal-import.png)](docs/unreal-import.png) |

- **Blender** — Choose **File → Import → glTF 2.0** and open the `.glb`. If the car looks gray, switch to **Material Preview** to see the paint and glass.
- **Unreal Engine** — Drag the `.glb` into the Content Browser and review the import settings. Use **File → Import Into Level** to place it in the current level.

The GLB contains the highest-detail vehicle mesh (LOD0) and, optionally, its armature and skin weights. It excludes Unreal Engine levels, Blueprint logic and lower levels of detail.

## Running from source

This repository contains the full Python source code and requires Python 3.10 or newer (the desktop UI uses Python's built-in Tkinter).

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
tesla-unreal-export gui
```

The Windows EXE is distributed only through GitHub Releases; the repository does not include EXE build scripts.

## Use and license

This independent project is unaffiliated with Tesla, Inc. **This project does not provide Tesla APK packages or installers.** If you need an app package, search for Tesla on [APKPure](https://apkpure.com/) and download a historical version (Tesla Android `4.63.5` or newer is required). The repository also includes no vehicle models. Only work with content you have permission to use, and verify that any package comes from a lawful source and is safe to use.

The code is licensed under the [Apache License 2.0](./LICENSE). Vehicle side views come from Tesla's online configurator. Third-party images and trademarks belong to their respective owners.
