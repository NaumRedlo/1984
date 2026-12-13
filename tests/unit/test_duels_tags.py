import pytest

from services.duels import tags


@pytest.mark.parametrize("said,tournaments,stages,slots", [
    ("owc2024 qf nm2 quarterfinals osu! world cup melodic", ["owc2024"], ["qf"], ["NM2"]),
    ("owc2020 owc2020qffm1 osu! world cup freemod", ["owc2020"], ["qf"], ["FM1"]),
    ("sentinel tournament ver trt2 2 two", ["roundtable2"], [], []),
    ("The Roundtable custom map", ["roundtable"], [], []),
    ("moscow osu! event 2025 moe2025 main stage gf grand finals", ["moe2025"], ["gf"], []),
    ("gf grand finals tb tiebreaker custom perennial", ["perennial"], ["gf"], ["TB"]),
    ("Round of 16 OWC 2023 HD1", ["owc2023"], ["ro16"], ["HD1"]),
    ("osu! World Cup 2022 Semi Finals DT4", ["owc2022"], ["sf"], ["DT4"]),
    ("owc2025 qlf qualifiers nm3", ["owc2025"], ["qualifiers"], ["NM3"]),
    ("sfx final fantasy nm1 f", [], [], []),
    (None, [], [], []),
])
def test_tournament_tags_are_read_in_every_spelling(said, tournaments, stages, slots):
    found = tags.read(said)
    assert (found["tournaments"], found["stages"], found["slots"]) == (tournaments, stages, slots)
    assert found["raw"] == (said or "")


@pytest.mark.parametrize("title,version,length,trimmed", [
    ("Kyouran Hey Kids!! (TV Size)", "Insane", 130, True),
    ("Song (Cut Ver.)", "Extra", 95, True),
    ("Song (Cut Ver.)", "Extra", 120, False),
    ("Song (Sped Up Ver.)", "Expert", 180, True),
    ("Song", "Speed Up", 180, True),
    ("Song", "TV Ver.", 180, True),
    ("Speedcore 300", "Extra", 180, False),
    ("Blue Zenith", "FOUR DIMENSIONS", 240, False),
    ("Song (Game Ver.)", "Insane", 120, False),
    ("Song", "Game Ver. Extra", 120, False),
])
def test_cut_sped_up_and_tv_size_versions_are_spotted(title, version, length, trimmed):
    assert tags.trimmed(title, version, length=length) is trimmed



def test_a_description_names_the_tournament_in_words_but_plain_words_are_no_stage():
    said = ("<div>This map was used in the <a href='x'>osu! World Cup 2024</a> Round of 16 as Hard Rock 2 and in the final chorus "
            "the streams get faster.</div>")
    found = tags.read("", said)
    assert (found["tournaments"], found["stages"], found["slots"]) == (["owc2024"], ["ro16"], ["HR2"])
    assert tags.read("", "Mapped for the Moscow osu! Event 2025, Free Mod 3, Grand Finals &amp; tie breaker")["slots"] == ["FM3", "TB"]
    assert tags.read("", "a hidden 1 gem with a final section")["tournaments"] == []
    assert tags.read("perennial", "used as NoMod 4 in the finals")["slots"] == ["NM4"]
    assert tags.read("perennial", "used as NoMod 4 in the finals")["stages"] == []


async def test_a_set_description_is_asked_once_and_kept():
    class Osu:
        asked = 0

        async def get_beatmapset(self, set_id):
            Osu.asked += 1
            return {"description": {"description": "<p>osu! World Cup 2023 Semifinals</p>"}}

    tags.described_sets.clear()
    osu = Osu()
    assert await tags.description_of(osu, 77) == await tags.description_of(osu, 77)
    assert Osu.asked == 1 and tags.read("", await tags.description_of(osu, 77))["stages"] == ["sf"]
    assert await tags.description_of(None, 77) == "" and await tags.description_of(osu, None) == ""


@pytest.mark.parametrize("name,doubted", [
    ("Song (TV Edit)", True), ("Song (Short Ver.)", True), ("Song -Game Ver.-", True), ("Song (Movie Ver.)", True),
    ("Song [Anime Size]", True), ("Song (Nightcore Mix)", True), ("Song (Cut)", True), ("Song [Short]", True),
    ("Cut To The Feeling", False), ("Short Change Hero", False), ("Video Game Over", False), ("Song (Extended Ver.)", False),
])
def test_names_that_only_may_be_shortened_are_doubted(name, doubted):
    assert tags.doubted(name) is doubted


def test_a_shortened_word_in_the_mappers_tags_is_a_doubt_and_not_a_verdict():
    assert tags.tagged_short(tags.read("anime tv size opening"))
    assert tags.tagged_short(tags.read("nightcore remix"))
    assert not tags.tagged_short(tags.read("owc2024 qf nm2"))
    assert not tags.tagged_short(None)
    assert not tags.trimmed("Song", "Insane")


@pytest.mark.parametrize("name", ["Song (TV-Size)", "Song [Sped-Up]", "Song [TV_Ver]", "Song [Speed_Up]"])
def test_hyphenated_and_underscored_trimmed_tags_match(name):
    assert tags.trimmed(name) is True


@pytest.mark.parametrize("name", ["Song (Cut-Ver.)", "Song [Cut_Ver]"])
def test_hyphenated_and_underscored_cut_ver_respects_length(name):
    assert tags.cut_ver(name) is True
    assert tags.trimmed(name, length=90) is True
    assert tags.trimmed(name, length=130) is False
    assert tags.doubted(name) is True


@pytest.mark.parametrize("name", ["Song (Short-Ver.)", "Song [TV_Edit]", "Song (Anime-Size)"])
def test_hyphenated_and_underscored_doubted_variants_match(name):
    assert tags.doubted(name) is True
