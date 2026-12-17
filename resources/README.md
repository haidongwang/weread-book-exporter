PDF Squeezer 最大压缩配置

本目录已包含最大压缩配置。如需更换，在 PDF Squeezer 的压缩配置管理中选中所需方案，再单独导出为：

pdf-squeezer-maximum.pdfscp

放在本目录中。App 将通过 --profile 显式使用此文件，同时保留 --verbose 和 --replace。
配置文件不可包含多个方案：pdfs 遇到多个方案只使用第一个。

配置缺少或为空时，App 会提示补充。
“最大压缩”取决于该配置的图片分辨率、质量等设置，实际压缩率取决于 PDF 内容。
