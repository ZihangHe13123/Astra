"""Shared WeChat archive markers, independent of the optional client."""

# How each thing that came with a message starts, on a line after the person's own words (see _content).
# The archive keeps words and attachments as one text, and followups/recent.py tells them apart by these.
QUOTE_MARK = "[引用: "
FILE_MARK = "[文件: "
FILE_BODY_MARK = "[文件内容开始: "
VIDEO_MARK = "[视频"
IMAGE_MARK = "[图片"
VOICE_MARK = "[语音]"
