# Recvoery-Builder

通用 TWRP / OrangeFox 构建工作流，以及可复用的 `vendor_boot` 重打包工具。仓库不绑定任何机型、厂商或设备树路径。

## 包含内容

- `.github/workflows/TWRP-Recovery-Builder-zh.yml`：Android 8+ TWRP，支持 `recovery` / `boot` / `vendor_boot`。
- `.github/workflows/twrp_legacy_builder.yml`：Android <8 的旧版 TWRP。
- `.github/workflows/OrangeFox-Recovery-Builder.yml`：OrangeFox，支持 `recovery` / `boot` / `vendorboot`。
- `tools/`：解析、生成、校验、重打包 `vendor_boot` 的独立脚本。

仓库不再附带示例原厂镜像：裁剪过的镜像不能当 AVB 模板，留着只会误导。请通过
`stock_vendor_boot` 或设备树的 `prebuilt/vendor_boot_stock.img` 提供完整镜像。

## 工作流用法

在 Actions 页面手动运行，按目标机型填写：

| 输入 | 说明 |
| --- | --- |
| `device_tree_repo_url` / `DEVICE_TREE` | 设备树仓库地址（任意 git 仓库） |
| `device_tree_branch` / `DEVICE_TREE_BRANCH` | 设备树分支 |
| `device_tree_path` / `DEVICE_PATH` | 设备树在源码中的路径，如 `device/vendor/codename` |
| `build_target` / `BUILD_TARGET` | `recovery`、`boot` 或 `vendor_boot` / `vendorboot` |
| `vendor_boot_repack` / `VENDOR_BOOT_REPACK` | `auto`、`dual`、`single`、`off` |
| `stock_vendor_boot` / `STOCK_VENDOR_BOOT` | 原厂 `vendor_boot` 的 URL 或路径，可留空 |
| `vendor_boot_pad_to` / `VENDOR_BOOT_PAD_TO` | `auto`、`0` 或字节数 |
| `vendor_boot_permissive` / `VENDOR_BOOT_PERMISSIVE` | 是否追加 `androidboot.selinux=permissive` |
| `vendor_boot_avb` / `AVB` | 是否补 AVB footer + vbmeta（默认开启；模板必须带合法 footer） |

`vendor_boot` 目标只会在 `vendor_boot_repack != off` 时执行重打包。

### 原厂 vendor_boot 从哪里来

按以下顺序查找，找到即用：

1. 输入 `stock_vendor_boot` / `STOCK_VENDOR_BOOT`（`http(s)://` 会下载，其他值按路径处理）；
2. 设备树里的 `prebuilt/vendor_boot_stock.img`（推荐，跟随设备树版本走）；
3. 都没有：`auto` 退化为 `single`，`dual` 直接报错。

仓库根目录的 `prebuilt/vendor_boot_stock.img` 只在本机自行放置时才会被 `USE_BUNDLED_STOCK=1` 使用，默认不查找。

### AVB footer

系统侧对 `vendor_boot` 跑 `avb_slot_verify`，分区末尾没有 64 字节 `AVBf` footer 时会失败：
`avb_slot_verify result:6` → `Failed to mount /system` → `Kernel panic - exitcode=0x00007f00`。
开启 `vendor_boot_avb` 后会从原厂镜像把 **vbmeta（2304B）+ footer（64B）** 搬到新镜像尾部，分区总长保持 `BOARD_VENDOR_BOOTIMAGE_PARTITION_SIZE`。

要求与限制：

- 模板只要求**末尾是合法 `AVBf` footer**。完整分区镜像可以；由“原厂数据段 + 原厂 2304B vbmeta + footer”拼成的紧凑模板（本设备 `prebuilt/vendor_boot_stock.img`，27,908,416B）同样有效，重打包时自动补零到分区大小。
- 原厂 `vbmeta_a.img` 是链式校验：`vendor_boot` 一项指向独立公钥（sha1 `4b1fc1cd…`），顶层 vbmeta 里没有 vendor_boot 的 hash；vendor_boot 自己的 vbmeta 由 OEM 私钥签名，只能整段复制，绝不能重签。
- OEM vbmeta 里可能带 hash descriptor（tag 2，哈希原厂数据段）。重打包后该 digest 必然对不上，但 **vbmeta 签名本身仍然有效**，链式校验看的是签名/公钥；本机原厂镜像 `vendor_boot_v3_avb.img` 就是这样工作的。工具会原样搬运并打印 `WARN`，不再拒绝。
- `check_vendor_boot.py` 会打印 `signed yes/no (N B auth, algorithm X)`、descriptor 列表，以及 hash descriptor 与当前数据段是否匹配（只作提示，不判 FAIL）。
- 只需要 TWRP、不关心系统启动时可把 `vendor_boot_avb` 设为 `false`（TWRP 本身不校验 footer）。

### bootconfig

`BOARD_BOOTCONFIG` 是 **key=value 列表**，不是文件路径：构建时会对每一项 `printf "%s\n"` 后写进
bootconfig 段。写成 `$(DEVICE_PATH)/prebuilt/bootconfig` 会把路径字符串原样写进镜像，
`ro.hardware` 不会被设置，first stage init 找不到硬件配置。

`tools/repack_vendor_boot.sh` 遇到这种镜像时，会用 `$DEVICE_TREE/prebuilt/bootconfig`（或仓库根
`prebuilt/bootconfig`）覆盖 bootconfig 段；`check_vendor_boot.py` 会把「像路径」或缺少
`androidboot.hardware` 判为 **FAIL**。

## vendor_boot 重打包模式

| 模式 | platform 片段 | recovery 片段 | 适用情况 |
| --- | --- | --- | --- |
| `dual` | 原厂 | 构建产物 | 原厂本身是多片段，且 bootloader 支持片段表（header v4） |
| `single` | 构建产物 | 无（合并为 platform） | bootloader 只认单片段，或 `vendor_boot` 里只有 TWRP |
| `auto` | 原厂为 v4、含 platform 且片段数 > 1 时用 `dual`；否则 `single` | 同左 | 默认 |
| `off` | 不改动 | 不改动 | 构建产物已可直接使用 |

> 部分设备的 bootloader 会把 `vendor_boot` 里的多个片段拼成一个 initramfs，`dual` 会导致解压失败/无限重启；这类设备请用 `single`。
> `auto` 只根据镜像结构判断，**不保证 bootloader 真的支持多片段**；原厂只有单片段或拿不准时请用 `single`。

`auto` 的判定顺序：

```text
构建产物有 recovery 片段：
  原厂 v4 且片段数 > 1 且含 platform  -> dual
  否则（无原厂 / v3 / 单片段 / 无 platform） -> single
构建产物没有 recovery 片段但 platform 非空 -> keep
否则用 ramdisk_dir 打包 -> single
```

`keep` 不会修改构建产物，只做校验。

## 工具

所有脚本只依赖 Python 3 标准库与 `lz4`、`cpio`，不读取机型常量。

```bash
# 查看镜像结构（header v3/v4 均可）
python3 tools/check_vendor_boot.py vendor_boot.img

# v3/v4 片段列表
python3 tools/extract_fragment.py vendor_boot.img --list
python3 tools/extract_fragment.py vendor_boot.img --type 2 --out recovery.lz4

# 用原厂镜像做模板，加入构建出的 recovery 片段
python3 tools/make_vendor_boot.py \
  --template stock_vendor_boot.img --recovery-lz4 recovery.lz4 \
  --pad-to 209715200 --out vendor_boot_fixed.img   # 换成目标分区字节数，0=不补

# 同上的完整写法：补 AVB footer + vbmeta，并修正 bootconfig
python3 tools/make_vendor_boot.py \
  --template stock_vendor_boot.img --recovery-lz4 recovery.lz4 \
  --avb --avb-template stock_vendor_boot.img --partition-size 104857600 \
  --bootconfig-file device/vendor/codename/prebuilt/bootconfig \
  --out vendor_boot_fixed.img

# 单片段：把 recovery ramdisk 作为 platform，丢掉其他片段
python3 tools/make_vendor_boot.py \
  --template vendor_boot.img --ramdisk-lz4 recovery.lz4 \
  --selinux-permissive --out vendor_boot_fixed.img

# 完整流程（自动选模式、自动补零、自动校验）
STOCK_VENDOR_BOOT=stock_vendor_boot.img \
DEVICE_TREE=device/vendor/codename \
MODE=auto PAD_TO=auto PERMISSIVE=1 \
bash tools/repack_vendor_boot.sh out/target/product/codename/vendor_boot.img

# auto 模式回归测试（合成 v3/v4 镜像，不需要真机镜像）
bash tools/test_repack_auto.sh
```

`make_vendor_boot.py` 还支持 `--fragment TYPE=PATH`（如 `--fragment dlkm=dlkm.lz4`）和 `--drop TYPE`，用于保留/替换原厂的其他片段。

## 约束

- 片段必须是 **lz4 legacy 帧**（`lz4 -l`），不是 modern frame。
- `platform` 片段里的内核模块必须与目标内核的 vermagic 匹配；换机型或换固件必须换原厂 `vendor_boot`。
- header v3 没有片段表，只能写入一个 ramdisk，`dual` 不可用。
- `PAD_TO=auto` 从设备树的 `BoardConfig.mk` 读取 `BOARD_VENDOR_BOOTIMAGE_PARTITION_SIZE`；读不到则不补零。
- 重打包前会备份为 `<image>.orig`（仅在不存在时创建），校验失败不会覆盖构建产物。
