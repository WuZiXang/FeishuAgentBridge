"""示例日程。时间以当天零点起算的分钟数表示，同一天内要求 start < end。"""


def overlaps(first: tuple[int, int], second: tuple[int, int]) -> bool:
    """两段左闭右开的时间 [start, end) 有公共时段才算重叠。"""
    return max(first[0], second[0]) < min(first[1], second[1])


if __name__ == "__main__":
    morning = (540, 600)
    assert not overlaps(morning, (600, 630))
    assert overlaps(morning, (595, 630))
    print("Schedule checks passed")
