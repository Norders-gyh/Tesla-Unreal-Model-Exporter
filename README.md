# <img src="tesla_unreal_exporter/assets/icon.png" alt="" width="40" align="absmiddle"> Tesla Unreal Model Exporter

**简体中文** · [English](./README.en.md)　｜　[许可证](./LICENSE)

面向 Windows 的车辆模型导出工具。可将 Tesla Android 应用中的车辆模型保存为 **GLB**，在 Blender 或 Unreal Engine 中查看和编辑。支持批量选择车型、搭配车漆和轮毂，以及保留骨骼和蒙皮。

**下载**　Windows 可执行版请前往 [GitHub Releases](https://github.com/Norders-gyh/Tesla-Unreal-Model-Exporter/releases/latest) 下载 `tesla-unreal-export.exe`。本仓库仅包含 Python 源代码，不托管编译后的 EXE，也不包含 EXE 打包脚本。

**安装包说明**　本项目不提供 Tesla APK 或安装包下载。如需安装包，可前往 [APKPure](https://apkpure.com/) 搜索 Tesla 并下载历史版本（仅支持 Tesla Android `4.63.5` 及以上版本）。请自行确认安装包来源合法与安全。

![中文界面，左侧为导出设置，右侧选中了新款 Model Y、Cybertruck 和 Model 3](docs/gui.png)

*上图使用示例数据。右上角可切换中文和英文。将鼠标悬停在某一行，页头会显示该车型的侧视图。*

## 车型与配置

以 Tesla Android `4.63.5-4961` 为例，车型列表包含 **11 个车型版本、42 套轮毂和 20 种车漆**。可用配置因车型和应用版本而异。

| 车系 | 版本数 | 年款与版本 |
| --- | ---: | --- |
| Model Y | 4 | 2020–2024、Juniper（2025+）、Standard（E41）、长轴版 Model Y L（E80） |
| Model 3 | 2 | 2017–2023、Highland（2024+） |
| Model S / Model X | 各 2 | 早期版和 Palladium（2021+） |
| Cybertruck | 1 | — |

侧视图用于区分年款，固定显示参考车漆和轮毂。修改选装配置后，缩略图保持不变。

## 在 3D 软件中查看

每个 `.glb` 文件包含一辆车的网格、材质和内嵌贴图。下图展示同一款 Model Y 在两种软件中的效果。

| Blender · 实体着色 | Unreal Engine · 关卡预览 |
| :---: | :---: |
| [![Blender 中的灰色 Model Y](docs/blender-import.png)](docs/blender-import.png) | [![Unreal Engine 中的红色 Model Y](docs/unreal-import.png)](docs/unreal-import.png) |

- **Blender**　选择「文件 → 导入 → glTF 2.0」，打开 `.glb`。如果车身显示为灰色，切换到「材质预览」查看车漆和玻璃。
- **Unreal Engine**　将 `.glb` 拖入内容浏览器，检查导入选项。需要放入当前关卡时，可使用「文件 → 导入到关卡」。

GLB 保留最高细节级别（LOD0）的车辆模型，可选骨骼和蒙皮。文件不包含完整的 Unreal Engine 关卡、蓝图逻辑或其他 LOD。

## 从源码运行

本仓库包含完整 Python 源代码，需要 Python 3.10 或更高版本（桌面界面使用 Python 自带的 Tkinter）。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
tesla-unreal-export gui
```

Windows EXE 仅通过 GitHub Releases 分发，仓库不包含 EXE 打包脚本。

## 使用与许可

这是独立开发的工具，与 Tesla, Inc. 无关联。**本项目不提供 Tesla APK 或安装包下载**；如需安装包，可前往 [APKPure](https://apkpure.com/) 搜索 Tesla 并下载历史版本（仅支持 Tesla Android `4.63.5` 及以上版本）。仓库也不包含车辆模型。请仅处理你有权使用的内容，并自行确认安装包来源合法与安全。

项目代码采用 [Apache License 2.0](./LICENSE)。界面中的车型侧视图来自 Tesla 官网配置器，第三方图片和商标的权利归各自所有者。
