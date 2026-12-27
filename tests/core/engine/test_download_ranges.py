"""core.engine.part_ranges의 파트 크기 결정·구간 분할 박제 테스트.

목적은 "올바른 동작" 검증이 아니라 현재 동작의 보존이다 (#27).
구현이 download/download.py에서 core/downloaders/ranges.py로 이동해 import 경로만 갱신 (#50).
지금 자리는 core/engine/part_ranges.py다 (#466).
"""

import pytest

from core.engine.part_ranges import (
    decide_part_size,
    shrink_part_size,
    split_ranges,
    split_span,
)

MB = 1024 * 1024


class TestDecidePartSize:
    """decide_part_size의 content_type·해상도별 가중치 박제."""

    @pytest.mark.parametrize(
        ("content_type", "resolution", "expected"),
        [
            # clip은 해상도와 무관하게 항상 1MB. 엔진에 오는 클립 값은 URL의 "clips"가 아니라
            # ContentType을 거친 "clip"이다 — "clips"를 박제해 분기가 닿지 않는 것을 놓쳤다 (#584)
            ("clip", 1080, 1 * MB),
            ("clip", 720, 1 * MB),
            ("clip", 144, 1 * MB),
            # video는 해상도별 가중치
            ("video", 144, 1 * MB),
            ("video", 360, 2 * MB),
            ("video", 480, 2 * MB),
            ("video", 720, 5 * MB),
            ("video", 1080, 10 * MB),
            ("video", 1440, 10 * MB),
            # 경계 케이스: 목록에 없는 해상도는 전부 else 분기(10MB)로 떨어진다
            ("video", 0, 10 * MB),
            ("video", 719, 10 * MB),
        ],
    )
    def test_decide_part_size(self, content_type: str, resolution: int, expected: int) -> None:
        """조합별 part_size를 현재 동작 그대로 고정한다."""
        assert decide_part_size(content_type, resolution) == expected


class TestSplitRanges:
    """split_ranges의 (start, end) 구간 분할 결과 박제."""

    @pytest.mark.parametrize(
        ("total_size", "part_size", "expected"),
        [
            # 정확히 나누어떨어지는 경우
            (20, 10, [(0, 9), (10, 19)]),
            # 나머지가 있는 경우: 마지막 구간은 total_size - 1에서 끝난다
            (25, 10, [(0, 9), (10, 19), (20, 24)]),
            # total이 part보다 작으면 구간 1개
            (5, 10, [(0, 4)]),
            # total == part
            (10, 10, [(0, 9)]),
            # 경계 케이스: 1바이트 파일
            (1, 10, [(0, 0)]),
            # 경계 케이스: 0바이트 파일이면 구간 없음
            (0, 10, []),
        ],
    )
    def test_split_ranges(self, total_size: int, part_size: int, expected: list) -> None:
        """total_size·part_size 조합별 분할 결과를 현재 동작 그대로 고정한다."""
        assert split_ranges(total_size, part_size) == expected

    def test_realistic_720p_video(self) -> None:
        """실제와 유사한 조합: 10.5MB 파일을 720p part_size(5MB)로 분할."""
        total_size = 10 * MB + 512 * 1024  # 10.5MB
        part_size = decide_part_size("video", 720)  # 5MB

        ranges = split_ranges(total_size, part_size)

        assert ranges == [
            (0, 5 * MB - 1),
            (5 * MB, 10 * MB - 1),
            (10 * MB, total_size - 1),
        ]

    @pytest.mark.parametrize(
        ("total_size", "part_size"),
        [(1, 1), (99, 10), (100, 10), (101, 10), (10 * MB + 3, 2 * MB)],
    )
    def test_ranges_cover_whole_file_without_gap(self, total_size: int, part_size: int) -> None:
        """분할 구간이 빈틈·겹침 없이 파일 전체 [0, total_size-1]을 덮는 불변식을 고정한다."""
        ranges = split_ranges(total_size, part_size)

        assert ranges[0][0] == 0
        assert ranges[-1][1] == total_size - 1
        for (_, prev_end), (next_start, _) in zip(ranges, ranges[1:]):
            assert next_start == prev_end + 1


def _whole(size: int) -> list[tuple[int, int]]:
    """파일 전체를 받을 때의 범위 목록."""
    return [(0, size - 1)]


class TestShrinkPartSize:
    """받을 양이 적을 때 파트 크기를 줄이는 규칙 (#207)."""

    @pytest.mark.parametrize(
        ("size", "part_size", "parts"),
        [
            (1 * MB - 1, 1 * MB, 1),
            (1 * MB, 1 * MB, 1),
            (1 * MB + 1, 1 * MB, 2),
            (4 * MB - 1, 1 * MB, 4),
            (4 * MB, 1 * MB, 4),
            (4 * MB + 1, 1 * MB + 1, 4),
            (9 * MB, 9 * MB // 4, 4),
            (20 * MB, 5 * MB, 4),
            (30 * MB, 15 * MB // 2, 4),  # 줄이지 않으면 10MB 파트 3개
        ],
    )
    def test_small_file_is_split_into_four_parts_of_1mb_or_more(
        self, size: int, part_size: int, parts: int
    ) -> None:
        """1080p 파일이 30MB 이하이면 파트 크기는 크기의 1/4과 1MB 가운데 큰 값이어야 한다.

        주석의 경우마다 크기, 해상도로 정한 파트 크기 10MB
        -> 파트 크기, 파트 수
        """
        shrunk = shrink_part_size(decide_part_size("video", 1080), _whole(size))

        assert shrunk == part_size
        assert len(split_ranges(size, shrunk)) == parts

    @pytest.mark.parametrize("resolution", [144, 360, 480, 720, 1080, 1440])
    @pytest.mark.parametrize("extra", [1, MB])
    def test_file_already_in_four_parts_keeps_its_part_size(
        self, resolution: int, extra: int
    ) -> None:
        """해상도로 정한 크기로 파트가 4개 이상이면 파트 크기가 그대로여야 한다.

        파일 크기 = 해상도의 파트 크기 3배 + 1바이트 · + 1MB, 4배 ± 1바이트, 100배
        -> 파트 크기 == decide_part_size
        """
        base = decide_part_size("video", resolution)

        for size in (3 * base + extra, 4 * base - 1, 4 * base, 4 * base + 1, 100 * base):
            assert shrink_part_size(base, _whole(size)) == base

    @pytest.mark.parametrize("size", [1, MB, 3 * MB, 5 * MB, 500 * MB])
    def test_clip_keeps_1mb_parts(self, size: int) -> None:
        """클립은 크기와 관계없이 1MB 파트여야 한다.

        content_type "clip", 1바이트 ~ 500MB
        -> 1MB
        """
        assert shrink_part_size(decide_part_size("clip", 1080), _whole(size)) == MB

    @pytest.mark.parametrize("resolution", [144, 480, 720, 1080])
    @pytest.mark.parametrize("edge", [1 * MB, 4 * MB, 40 * MB])
    @pytest.mark.parametrize("offset", [-1, 0, 1])
    def test_every_byte_belongs_to_exactly_one_part(
        self, resolution: int, edge: int, offset: int
    ) -> None:
        """줄인 파트 크기로 나눈 범위는 파일의 모든 바이트를 한 번씩 담아야 한다.

        파일 크기 1MB · 4MB · 40MB의 -1 · 0 · +1바이트
        -> 첫 범위는 0에서 시작, 다음 범위는 앞 범위 바로 뒤에서 시작, 마지막 범위는 끝 바이트에서 끝남
        """
        size = edge + offset
        part_size = shrink_part_size(decide_part_size("video", resolution), _whole(size))

        position = 0
        for start, end in split_ranges(size, part_size):
            assert start == position
            assert end >= start
            position = end + 1
        assert position == size

    @pytest.mark.parametrize(
        ("sizes", "part_size", "requests"),
        [
            ([8 * MB], 2 * MB, 4),
            ([3 * MB, 3 * MB, 3 * MB], 9 * MB // 4, 6),  # 전에는 3
            ([6 * MB, MB, MB], 2 * MB, 5),  # 전에는 3
            ([MB // 2, MB // 2, MB // 2], MB, 3),  # 합이 4MB보다 작다
            ([2 * MB] * 4, 10 * MB, 4),  # 이미 4개다
            ([9 * MB, 1000, 1000, 1000], 10 * MB, 4),  # 이미 4개다
            ([MB] * 50, 10 * MB, 50),
        ],
    )
    def test_separate_ranges_are_judged_by_the_received_bytes(
        self, sizes: list[int], part_size: int, requests: int
    ) -> None:
        """떨어진 범위 여럿이면 받는 바이트의 합으로 줄이고, 늘어나는 요청은 3개 이하여야 한다.

        주석의 경우마다 범위의 크기 목록, 100MB씩 떨어진 자리, 해상도로 정한 파트 크기 10MB
        -> 파트 크기, 나눈 뒤의 요청 수
        """
        base = decide_part_size("video", 1080)
        spans = [(n * 100 * MB, n * 100 * MB + size - 1) for n, size in enumerate(sizes)]

        shrunk = shrink_part_size(base, spans)

        count = sum(len(split_span(first, last, shrunk)) for first, last in spans)
        before = sum(len(split_span(first, last, base)) for first, last in spans)
        assert (shrunk, count) == (part_size, requests)
        assert count - before <= 3

    def test_empty_file_has_no_parts(self) -> None:
        """0바이트 파일이면 파트가 없어야 한다.

        크기 0, 1080p
        -> 빈 목록
        """
        assert split_ranges(0, shrink_part_size(10 * MB, _whole(0))) == []
