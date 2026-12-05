# 适配4.5、5.2的内置mmd桥烘焙物理插件

**作者：rintrint/晓光忆时**

在 Blender 里用 MMD 9.32 烘焙角色物理。新导入的 VMD 可以边导入边烘焙，在 Blender 里改过的动作也可以一键重烘。烘好后会保存一份 VMD，并按上游 MMD Tools 的方式导回角色。

**支持 Windows 64 位 · Blender 4.5 / 5.2 · 已测试上游 MMD Tools 4.5.14。**

[下载插件 ZIP（v1.0.0）](https://github.com/DmXgDr/mmd-bridge-bake-blender-4.5-5.2/raw/refs/tags/v1.0.0/downloads/mmd_bridge_bake-1.0.0.zip)

## 安装

先安装并启用[上游 MMD Tools](https://github.com/MMD-Blender/blender_mmd_tools/releases)。在 Blender 的「偏好设置 → 获取扩展」右上角菜单选择「从磁盘安装」，选中上面的 ZIP 并启用插件。

## 新导入的动作

1. 选角色根空物体，照常导入或拖入角色动作 VMD。只想给骨架导入动作时，选骨架。
2. 勾选「导入时用桥烘焙物理」，确认角色的原模型，点击导入。

动作从你点击导入时的播放帧插入。合并到当前动作、创建新动作、使用 NLA、镜像等设置都沿用上游。纯表情、镜头和多文件导入照常使用原来的流程。

## 工程里已有的动作

选角色根空物体或骨架，在 **N 面板 → MMD → 内置 MMD 桥 · 角色物理** 点击 **一键使用内置MMD桥烘焙物理**。插件会把当前动作送进桥中，手改的关键帧和移动过的 NLA 条带也会一起计算。

第一次给旧工程烘焙，在「烘焙设置」里选一下原来的 PMX 或 PMD，并填入当初导入模型的缩放。结果优先保存到原动作文件夹，侧栏可以打开结果目录。

## 30 帧和 60 帧

「原 VMD 帧率」按动作文件本身选择。要直接烘成 **60 帧**，把工程设为 **60 fps**，物理采样率选「自动」或「60 fps」。从导入窗口烘焙时，记得关闭「更新场景设置」，上游勾选它会把工程设回 30 fps。

## 为什么更快

照常选原模型。插件会临时去掉网格，让后台 MMD 只载入骨骼和物理需要的数据。大动作文件在开始烘焙前只需检查骨骼名称。同一工程里再次烘焙时，如果送给桥的动作、模型物理和设置都一样，上次的结果通过校验后就能直接复用。

## 检查更新

在 **N 面板 → MMD → 内置 MMD 桥 · 角色物理** 点「检查更新」。发现新版会自动下载，通过校验后点「安装已下载的更新」即可。插件偏好设置里可以开启「启动 Blender 时检查并下载新版」。

## 项目来源

桥基于 [rintrint 的 MMDBridge](https://github.com/rintrint/mmdbridge)，Blender 集成来自[晓光忆时的 MMD Tools 3.6 续更版](https://github.com/DmXgDr/mmd-tools-3.6-continued)。物理由 [MikuMikuDance 9.32](https://sites.google.com/view/vpvp/) 计算。插件代码使用 GPL-3.0-or-later，各随附组件保留各自的许可和作者说明。
