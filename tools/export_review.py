"""按授权成片范围导出媒体审核历史，独立于视频特征快照。"""
if __package__:
    from .export_snapshot import main
else:
    from export_snapshot import main


if __name__ == "__main__":
    main(review=True)
