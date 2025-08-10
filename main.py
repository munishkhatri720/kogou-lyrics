import aiohttp
from json import loads, JSONDecodeError
from typing import Any, Self, Final
from dataclasses import dataclass, fields, field
import logging
from rich.table import Table
from rich.console import Console
from rich.logging import RichHandler
import base64
import asyncio
import re
from urllib.parse import urlencode, quote

TIMESTAMP_PATTERN: Final[re.Pattern] = re.compile(r"^\[(\d{2}):(\d{2}).(\d{2})\](.*)$")

logging.basicConfig(level=logging.INFO, handlers=[RichHandler()])


logger: logging.Logger = logging.getLogger("kogou")

console = Console()


class KogouError(Exception):
    def __init__(self, message: str, status_code: int = 500):
        super().__init__(message)
        self.status_code = status_code

    def __str__(self) -> str:
        return f"KogouError(status_code={self.status_code}, message={self.args[0]})"


@dataclass
class LrcLine:
    startTimeMs: int
    text: str
    endTimeMs: int = field(default=0)

    def time_string(self, hms: bool = True) -> str:
        return (
            f"{self.startTimeMs // 60000:02}m {(self.startTimeMs // 1000) % 60:02}s {self.startTimeMs % 1000 // 10:02}ms"
            if hms
            else f"{self.startTimeMs // 60000:02}:{(self.startTimeMs // 1000) % 60:02}.{self.startTimeMs % 1000 // 10:02}"
        )


@dataclass
class Lyrics:
    lines: list[LrcLine]
    plaintext: str
    provider: str = field(default="Kugou")
    synced: bool = field(default=False)

    @staticmethod
    def __extract_lrc(line: str) -> tuple[int, str]:
        match = TIMESTAMP_PATTERN.match(line)
        if not match:
            raise ValueError(f"Invalid line format: {line}")
        minutes, seconds, milliseconds = map(int, match.groups()[:3])
        return minutes * 60 * 1000 + seconds * 1000 + milliseconds * 10, match.group(
            4
        ).strip()

    @classmethod
    def from_base64(cls, lyrics: str) -> Self:
        decoded = base64.b64decode(lyrics.encode("utf-8")).decode("utf-8")
        lines = decoded.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        lines = [line for line in lines if TIMESTAMP_PATTERN.match(line)]
        lyrics_lines: list[LrcLine] = []

        cursor: int = 0
        for i, line in enumerate(lines):
            start, text = cls.__extract_lrc(line)
            if text.lower().startswith("lyrics by"):
                cursor = i + 1
            if text.lower().startswith("composed by"):
                cursor = i + 1
            if text.lower().startswith("produced by"):
                cursor = i + 1

            lyrics_lines.append(LrcLine(startTimeMs=start, text=text))
        lyrics_lines = lyrics_lines[cursor:]
        return cls(
            lines=lyrics_lines,
            plaintext="\n".join(line.text for line in lyrics_lines),
            synced=True,
        )


@dataclass
class SongInfo:
    album_name: str
    album_id: str
    bitrate: int
    duration: int
    hash: str
    audio_id: int
    filename: str
    songname: str
    songname_original: str
    singername: str
    extname: str

    def __post_init__(self) -> None:
        self.songname = self.songname.replace("、", ", ")
        self.singername = self.singername.replace("、", ", ")

    def formated_duration(self) -> str:
        hour, minute = divmod(self.duration, 3600)
        minute, second = divmod(minute, 60)

        if hour:
            return (
                f"{hour:02}:{minute:02}:{second:02}"
                if hour
                else f"{minute:02}:{second:02}"
            )
        return f"{minute:02}:{second:02}"


async def get_lyrics(*, session: aiohttp.ClientSession, id: str, accesskey: str) -> str:
    async with session.get(
        "https://krcs.kugou.com/download?ver=1&man=yes&client=pc&fmt=lrc",
        params={"id": id, "accesskey": accesskey},
    ) as response:
        if response.status != 200:
            raise KogouError(
                f"Failed to fetch lyrics, status code: {response.status}",
                status_code=response.status,
            )
        data = await response.json()
        if data.get("status") == 200 and data.get("content", ""):
            return data["content"]
        else:
            raise KogouError(
                f"Failed to fetch lyrics, status code: {response.status}, error_code: {data.get('error_code', '0')}",
                status_code=response.status,
            )


async def get_lyrics_candidate(
    *, session: aiohttp.ClientSession, hash: str
) -> tuple[str, str]:
    async with session.get(
        f"https://krcs.kugou.com/search?ver=1&man=yes&client=mobi&hash={hash}"
    ) as response:
        if response.status != 200:
            raise KogouError(
                f"Failed to fetch lyrics, status code: {response.status}",
                status_code=response.status,
            )
        data = await response.json()
        if len(data.get("candidates", [])) == 0:
            raise KogouError(
                "No lyrics candidates found for the given hash",
                status_code=response.status,
            )
        candidate = data["candidates"][0]
        return candidate["id"], candidate["accesskey"]


async def search_tracks(
    *, session: aiohttp.ClientSession, keyword: str
) -> list[SongInfo]:
    params = {
        "version": "9108",
        "plat": "0",
        "pagesize": "0",
        "showtipe": "0",
        "keyword": keyword,
    }
    qs = urlencode(params, quote_via=quote)
    async with session.get(
        "https://mobileservice.kugou.com/api/v3/search/song?" + qs
    ) as response:
        if response.status != 200:
            raise KogouError(
                f"Failed to fetch data, status code: {response.status}",
                status_code=response.status,
            )

        data = await response.text()

        try:
            data = loads(data)
        except JSONDecodeError as e:
            logger.error(f"Failed to decode JSON response: {e}")
            raise KogouError(
                "Invalid JSON response from Kogou API", status_code=response.status
            )

        if data.get("status") == 1:
            total: int = data.get("data", {}).get("total", 0)
            infos: list[dict[str, Any]] = data.get("data", {}).get("info", [])
            logger.info("Total %d tracks found for keyword : '%s'", total, keyword)
            tracks: list[SongInfo] = []
            for info in infos:
                try:
                    tracks.append(
                        SongInfo(
                            **{
                                k: v
                                for k, v in info.items()
                                if k in (f.name for f in fields(SongInfo))
                            }
                        )
                    )
                except TypeError as e:
                    logger.error(f"Error creating SongInfo: {e} with data: {info}")
            return tracks

        else:
            raise KogouError(
                f"API returned an error: {data.get('error', 'Unknown error')}",
                status_code=response.status,
            )


def print_lyrics_table(lyrics: Lyrics, song: SongInfo) -> None:
    table = Table(title="Lyrics for " + song.songname, highlight=True)
    table.add_column("Time", style="dim", justify="right")
    table.add_column("Lyrics", style="green")

    for line in lyrics.lines:
        time_str = line.time_string()
        table.add_row(time_str, line.text)
    console.print(table)


def print_songs(keyword: str, songs: list[SongInfo]) -> None:
    table = Table(title=f"Kogou Search Results : {keyword}", highlight=True)
    table.add_column("Index.", style="dim", justify="right")
    table.add_column("Album Name", style="cyan")
    table.add_column("Song Name", style="magenta")
    table.add_column("Singer Name", style="green")
    table.add_column("Duration", style="yellow")
    table.add_column("Bitrate", style="blue")
    table.add_column("Hash", style="white", overflow="fold", no_wrap=True)
    for i, song in enumerate(songs, start=1):
        table.add_row(
            str(i),
            song.album_name,
            song.songname,
            song.singername,
            song.formated_duration(),
            f"{song.bitrate} kbps",
            song.hash,
        )
    console.print(table)


async def main(keyword: str):
    async with aiohttp.ClientSession(
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
        }
    ) as session:
        songs = await search_tracks(session=session, keyword=keyword)
        if not songs:
            logger.warning(f"❌ No songs found for keyword: {keyword}")
            return
        while True:
            print_songs(keyword, songs)
            try:
                idx = int(input("Enter the index of the song to fetch lyrics: ")) - 1
            except ValueError:
                break
            if idx < 0 or idx >= len(songs):
                logger.error("Invalid index selected.")
                return
            song = songs[idx]
            logger.info(f"Selected song: {song.songname} by {song.singername}")

            try:
                id, accesskey = await get_lyrics_candidate(
                    session=session, hash=song.hash
                )
                lyrics_base64 = await get_lyrics(
                    session=session, id=id, accesskey=accesskey
                )
                lyrics = Lyrics.from_base64(lyrics_base64)
                print_lyrics_table(lyrics=lyrics, song=song)
                break
            except KogouError as e:
                logger.error(f"Error fetching lyrics: {e}")
                logger.warning(
                    " ⚠️ Try to fetch lyrics again for different song or press Enter to exit."
                )
                await asyncio.sleep(2.5)


if __name__ == "__main__":
    while True:
        try:
            logger.info("Enter the song name you want to search (eg: Apt rose) :")
            keyword: str = input("-> : ")
            logger.info(f"🔍 Searching for : {keyword}")
            asyncio.run(main(keyword.strip()))
        except KogouError as e:
            logger.error(f"❌ Error : {e}")
        except KeyboardInterrupt:
            logger.warning("Exiting...")
            break
