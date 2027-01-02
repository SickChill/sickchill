import datetime
import inspect
import os
import re
import subprocess
import threading
import traceback
from collections import namedtuple

import subliminal
from babelfish import Language, language_converters
from guessit import guessit

import sickchill.helper.helpers
from sickchill import db, logger, settings
from sickchill.common import Quality
from sickchill.helper.common import MEDIA_EXTENSIONS, dateTimeFormat, episode_num, is_media_file
from sickchill.helper.network_timezones import sc_now, sc_timezone
from sickchill.show.History import History
from sickchill.show.Show import Show

# Extensions subliminal (and others) may write for sidecars — not only .srt
SUBTITLE_SAVE_EXTS = (".srt", ".ass", ".ssa", ".sub", ".idx", ".smi", ".vtt")


def _video_stem(video_path: str) -> str:
    """Basename stem for sidecar lookup without eating tags like [eztv.re]."""
    root, ext = os.path.splitext(video_path)
    if ext and ext.lower().lstrip(".") in MEDIA_EXTENSIONS:
        return root
    return video_path


def resolve_saved_subtitle_path(video, subtitle, subtitles_path, single: bool) -> str | None:
    """
    Locate the subtitle file that was actually written on disk.

    Prefer an explicit path on the subtitle object; otherwise probe common
    sidecar extensions next to the video (or under SUBTITLES_DIR).
    """
    for attr in ("path", "subtitle_path"):
        candidate = getattr(subtitle, attr, None)
        if candidate and os.path.isfile(candidate):
            return candidate

    stem = os.path.basename(_video_stem(video.name))
    suffix = "" if single else f".{subtitle.language.alpha2}"
    directory = subtitles_path or os.path.dirname(video.name)
    for ext in SUBTITLE_SAVE_EXTS:
        candidate = os.path.join(directory, f"{stem}{suffix}{ext}")
        if os.path.isfile(candidate):
            return candidate

    # Misconfigured MULTI: file may have been written without a language suffix
    if not single:
        for ext in SUBTITLE_SAVE_EXTS:
            candidate = os.path.join(directory, f"{stem}{ext}")
            if os.path.isfile(candidate):
                return candidate
    return None


# https://github.com/Diaoul/subliminal/issues/536
# provider_manager.register('napiprojekt = subliminal.providers.napiprojekt:NapiProjektProvider')
# 'legendastv' closed down
if "itasa" not in subliminal.provider_manager.names():
    subliminal.provider_manager.register("itasa = sickchill.providers.subtitle.itasa:ItaSAProvider")
if "wizdom" not in subliminal.provider_manager.names():
    subliminal.provider_manager.register("wizdom = sickchill.providers.subtitle.wizdom:WizdomProvider")
if "subscenter" not in subliminal.provider_manager.names():
    subliminal.provider_manager.register("subscenter = sickchill.providers.subtitle.subscenter:SubsCenterProvider")
if "subtitulamos" not in subliminal.provider_manager.names():
    subliminal.provider_manager.register("subtitulamos = sickchill.providers.subtitle.subtitulamos:SubtitulamosProvider")
if "bsplayer" not in subliminal.provider_manager.names():
    subliminal.provider_manager.register("bsplayer = sickchill.providers.subtitle.bsplayer:BSPlayerProvider")
if "opensubtitlescom" not in subliminal.provider_manager.names():
    subliminal.provider_manager.register("opensubtitlescom = subliminal.providers.opensubtitlescom:OpenSubtitlesComProvider")

subliminal.region.configure("dogpile.cache.memory")

PROVIDER_URLS = {
    "addic7ed": "https://www.addic7ed.com",
    "bsplayer": "http://bsplayer-subtitles.com",
    "itasa": "http://www.italiansubs.net/",
    "napiprojekt": "http://www.napiprojekt.pl",
    "opensubtitles": "https://www.opensubtitles.org",
    "opensubtitlescom": "https://www.opensubtitles.com",
    "podnapisi": "http://www.podnapisi.net",
    "subtitulamos": "https://www.subtitulamos.tv",
    "wizdom": "http://wizdom.xyz",
    "tvsubtitles": "http://www.tvsubtitles.net",
}


max_score = {}
Scores = namedtuple("Scores", "res percent min min_percent")


def log_scores(subtitle: subliminal.subtitle.Subtitle, video: subliminal.Video, user_score: int | None = None) -> Scores:
    if not max_score:
        max_score[subliminal.Episode] = sum(subliminal.score.episode_scores.values())
        max_score[subliminal.Movie] = sum(subliminal.score.movie_scores.values())

    score = subliminal.score.compute_score(subtitle, video)
    max_s = max_score[type(video)]
    min_percent = round(user_score / max_s * 100) if user_score is not None else 0
    return Scores(score, round(score / max_s * 100), user_score, min_percent)


class SubtitleProviderPool(object):
    _lock = threading.Lock()
    _creation = None
    _instance = None

    @staticmethod
    def __init_instance():
        with SubtitleProviderPool._lock:
            providers = enabled_service_list()
            provider_configs = {
                "addic7ed": {"username": settings.ADDIC7ED_USER, "password": settings.ADDIC7ED_PASS},
                "itasa": {"username": settings.ITASA_USER, "password": settings.ITASA_PASS},
                "opensubtitles": {"username": settings.OPENSUBTITLES_USER, "password": settings.OPENSUBTITLES_PASS},
                "opensubtitlescom": {"username": settings.OPENSUBTITLESCOM_USER, "password": settings.OPENSUBTITLESCOM_PASS},
                "subscenter": {"username": settings.SUBSCENTER_USER, "password": settings.SUBSCENTER_PASS},
            }

            SubtitleProviderPool._instance = subliminal.ProviderPool(providers=providers, provider_configs=provider_configs)

    def __init__(self):
        if SubtitleProviderPool._creation is None:
            SubtitleProviderPool._creation = sc_now()
            self.__init_instance()
        else:
            delta = datetime.timedelta(minutes=15)
            if SubtitleProviderPool._creation + delta < sc_now():
                SubtitleProviderPool._creation = sc_now()
                self.__init_instance()

    @staticmethod
    def reset():
        SubtitleProviderPool._creation = None

    def __getattr__(self, attr):
        """Delegate access to implementation"""
        return getattr(self._instance, attr)


def sorted_service_list():
    new_list = []
    lmgtfy = "https://blog.lmgtfy.com/?q=%s"

    for current_index, current_service in enumerate(settings.SUBTITLES_SERVICES_LIST):
        if current_service in subliminal.provider_manager.names():
            new_list.append(
                {
                    "name": current_service,
                    "url": PROVIDER_URLS[current_service] if current_service in PROVIDER_URLS else lmgtfy % current_service,
                    "image": current_service + ".png",
                    "enabled": settings.SUBTITLES_SERVICES_ENABLED[current_index] == 1,
                }
            )

    for current_service in subliminal.provider_manager.names():
        if current_service not in [service["name"] for service in new_list]:
            new_list.append(
                {
                    "name": current_service,
                    "url": PROVIDER_URLS[current_service] if current_service in PROVIDER_URLS else lmgtfy % current_service,
                    "image": current_service + ".png",
                    "enabled": False,
                }
            )
    return new_list


def enabled_service_list():
    return [service["name"] for service in sorted_service_list() if service["enabled"]]


def wanted_languages(sql_like=None):
    wanted = frozenset(settings.SUBTITLES_LANGUAGES).intersection(subtitle_code_filter())
    return (wanted, "%" + ",".join(sorted(wanted)) + "%" if settings.SUBTITLES_MULTI else "%und%")[bool(sql_like)]


def get_needed_languages(subtitles):
    if not settings.SUBTITLES_MULTI:
        return set() if "und" in subtitles else {from_code(language) for language in wanted_languages()}
    return {from_code(language) for language in wanted_languages().difference(subtitles)}


def subtitle_code_filter():
    return {code for code in language_converters["opensubtitles"].codes if len(code) == 3}


def needs_subtitles(subtitles, force_lang=None):
    if not wanted_languages():
        return False

    if isinstance(subtitles, str):
        subtitles = {subtitle.strip() for subtitle in subtitles.split(",") if subtitle.strip()}

    # if force language is set, we remove it from already downloaded subtitles
    if force_lang in subtitles:
        subtitles.remove(force_lang)

    if settings.SUBTITLES_MULTI:
        return wanted_languages().difference(subtitles)

    return "und" not in subtitles


def from_code(language):
    language = language.strip()
    if language and language in language_converters["opensubtitles"].codes:
        return Language.fromopensubtitles(language)

    return Language("und")


def name_from_code(code):
    return from_code(code).name


def code_from_code(code):
    return from_code(code).opensubtitles


def best_subtitle_preference_kwargs():
    """Kwargs for ProviderPool.download_best_subtitles HI / foreign-only preference.

    Subliminal 2.6 takes hearing_impaired and foreign_only; 2.7 takes subtitle_categories
    (comma-ordered n/hi/fo). Hearing-impaired wins when both settings are on, matching 2.6.
    With both settings off, 2.7 uses n,hi,fo so narrative stays first among equal scores.
    """
    params = inspect.signature(subliminal.ProviderPool.download_best_subtitles).parameters
    if "subtitle_categories" in params:
        # 2.7 filters omitted categories out; list all three so preference is order only.
        # Default n first matches 2.6 with hearing_impaired=False and foreign_only=False.
        if settings.SUBTITLES_HEARING_IMPAIRED:
            categories = "hi,n,fo"
        elif settings.SUBTITLES_FOREIGN_ONLY:
            categories = "fo,n,hi"
        else:
            categories = "n,hi,fo"
        return {"subtitle_categories": categories}
    return {
        "hearing_impaired": settings.SUBTITLES_HEARING_IMPAIRED,
        "foreign_only": settings.SUBTITLES_FOREIGN_ONLY,
    }


def download_subtitles(episode, force_lang=None):
    existing_subtitles = episode.subtitles

    if not needs_subtitles(existing_subtitles, force_lang):
        logger.debug(f"Episode already has all needed subtitles, skipping {episode.pretty_name}")
        return existing_subtitles, None

    if not force_lang:
        languages = get_needed_languages(existing_subtitles)
    else:
        languages = {from_code(force_lang)}

    if not languages:
        logger.debug("No subtitles needed for {episode.pretty_name}, skipping")
        return existing_subtitles, None

    subtitles_path = get_subtitles_path(episode.location)
    video_path = episode.location

    # Compute score thresholds dynamically from subliminal's current scoring tables.
    # Perfect match = hash - resolution - video_codec (subtitle for 720p is the same as for 1080p)
    # Non-perfect match = series + year + season + episode
    scores = subliminal.score.episode_scores
    if settings.SUBTITLES_PERFECT_MATCH:
        user_score = scores["hash"] - scores.get("resolution", 0) - scores.get("video_codec", 0)
    else:
        user_score = scores.get("series", 0) + scores.get("year", 0) + scores.get("season", 0) + scores.get("episode", 0)

    video = get_video(video_path, subtitles_path=subtitles_path, episode=episode)
    if not video:
        logger.debug(f"Exception caught in subliminal.scan_video for {episode.pretty_name}")
        return existing_subtitles, None

    providers = enabled_service_list()
    pool = SubtitleProviderPool()

    try:
        subtitles_list = pool.list_subtitles(video, languages)

        for provider in providers:
            if provider in pool.discarded_providers:
                logger.debug(f"Could not search in {provider} provider. Discarding for now")

        if not subtitles_list:
            logger.debug(f"No subtitles found for {episode.pretty_name}")
            return existing_subtitles, None

        for subtitle in subtitles_list:
            scores = log_scores(subtitle, video, user_score=user_score)
            logger.debug(
                f"[{subtitle.provider_name}] Subtitle score for {subtitle.id} is: {scores.res}/{scores.percent}% (min={scores.min}/{scores.min_percent}%)"
            )

        found_subtitles = pool.download_best_subtitles(
            subtitles_list,
            video,
            languages=languages,
            min_score=user_score,
            only_one=not settings.SUBTITLES_MULTI,
            **best_subtitle_preference_kwargs(),
        )

        saved = subliminal.save_subtitles(video, found_subtitles, directory=subtitles_path, single=not settings.SUBTITLES_MULTI, encoding="utf8")
    except IOError as error:
        if "No space left on device" in f"{error}":
            logger.warning("Not enough space on the drive to save subtitles")
        else:
            logger.warning(traceback.format_exc())
        return existing_subtitles, None
    except Exception:
        logger.info(f"Error occurred when downloading subtitles for: {video_path}")
        logger.exception(traceback.format_exc())
        return existing_subtitles, None

    # Older subliminal may return None; still chmod whatever was written to disk.
    written = saved or found_subtitles
    single = not settings.SUBTITLES_MULTI

    for subtitle in written:
        subtitle_path = resolve_saved_subtitle_path(video, subtitle, subtitles_path, single=single)
        if not subtitle_path:
            logger.warning(f"Saved subtitle for {episode.pretty_name} but could not locate sidecar (looked for .srt/.ass/… next to {video.name})")
        else:
            try:
                sickchill.helper.helpers.chmodAsParent(subtitle_path)
                sickchill.helper.helpers.fixSetGroupID(subtitle_path)
            except OSError as error:
                logger.debug(f"Could not set permissions on {subtitle_path}: {error}")

        History().log_subtitle(
            episode.show.indexerid, episode.season, episode.episode, episode.status, subtitle, log_scores(subtitle, video, user_score=user_score)
        )

        if settings.SUBTITLES_EXTRA_SCRIPTS and is_media_file(video_path) and not settings.EMBEDDED_SUBTITLES_ALL:
            run_subs_extra_scripts(episode, subtitle, video, single=single, subtitle_path=subtitle_path)

    new_subtitles = sorted({subtitle.language.opensubtitles for subtitle in found_subtitles})
    current_subtitles = sorted({subtitle for subtitle in new_subtitles + existing_subtitles}) if existing_subtitles else new_subtitles
    if not settings.SUBTITLES_MULTI and len(found_subtitles) == 1:
        new_code = found_subtitles[0].language.opensubtitles
        if new_code not in existing_subtitles:
            current_subtitles.remove(new_code)
        current_subtitles.append("und")

    return current_subtitles, new_subtitles


def refresh_subtitles(episode):
    video = get_video(episode.location)
    if not video:
        logger.debug("Exception caught in subliminal.scan_video, subtitles couldn't be refreshed")
        return episode.subtitles, None
    current_subtitles = get_subtitles(video)
    if episode.subtitles == current_subtitles:
        logger.debug(f"No changed subtitles for {episode.pretty_name}")
        return episode.subtitles, None
    else:
        return current_subtitles, True


def get_video(video_path, subtitles_path=None, subtitles=True, embedded_subtitles=None, episode=None):
    if not subtitles_path:
        subtitles_path = get_subtitles_path(video_path)

    try:
        video = subliminal.scan_video(video_path)

        # external subtitles
        if subtitles:
            video.subtitles.extend(subliminal.core.search_external_subtitles(video_path, directory=subtitles_path).values())

        if embedded_subtitles is None:
            embedded_subtitles = bool(not settings.EMBEDDED_SUBTITLES_ALL and video_path.endswith(".mkv"))

        # Let sickchill add more information to video file, based on the metadata.
        if episode is not None:
            refine_video(video, episode)

        subliminal.refine(video, embedded_subtitles=embedded_subtitles)
    except Exception as error:
        logger.info(traceback.format_exc())
        logger.debug(f"Exception: {error}")
        return None

    return video


def get_subtitles_path(video_path):
    if os.path.isabs(settings.SUBTITLES_DIR):
        new_subtitles_path = settings.SUBTITLES_DIR
    elif settings.SUBTITLES_DIR:
        new_subtitles_path = os.path.join(os.path.dirname(video_path), settings.SUBTITLES_DIR)
        dir_exists = sickchill.helper.helpers.makeDir(new_subtitles_path)
        if not dir_exists:
            logger.exception(f"Unable to create subtitles folder {new_subtitles_path}")
        else:
            sickchill.helper.helpers.chmodAsParent(new_subtitles_path)
    else:
        new_subtitles_path = os.path.dirname(video_path)

    return new_subtitles_path


def get_subtitles(video):
    """Return a sorted list of detected subtitles for the given video file."""
    result_list = []

    if not video.subtitle_languages:
        return result_list

    for language in video.subtitle_languages:
        if hasattr(language, "opensubtitles") and language.opensubtitles:
            result_list.append(language.opensubtitles)

    return sorted(result_list)


class SubtitlesFinder(object):
    """The SubtitlesFinder will be executed every hour but will not necessarly search and download subtitles.

    Only if the defined rule is true.
    """

    def __init__(self):
        self.amActive = False

    def run(self, force=False):
        if not settings.USE_SUBTITLES:
            return

        if not enabled_service_list():
            logger.warning("Not enough services selected. At least 1 service is required to search subtitles in the background")
            return

        self.amActive = True

        def dhm(td):
            days = td.days
            hours = td.seconds // 60**2
            minutes = (td.seconds // 60) % 60
            ret = ("", f"{days} days, ")[days > 0] + ("", f"{hours} hours, ")[hours > 0] + ("", f"{minutes} minutes")[minutes > 0]
            if days == 1:
                ret = ret.replace("days", "day")
            if hours == 1:
                ret = ret.replace("hours", "hour")
            if minutes == 1:
                ret = ret.replace("minutes", "minute")
            return ret.rstrip(", ")

        logger.info("Checking for missed subtitles")

        database = db.DBConnection()
        sql_results = database.select(
            "SELECT s.show_name, e.showid, e.season, e.episode, e.status, e.subtitles, e.subtitles_searchcount AS searchcount, e.subtitles_lastsearch AS lastsearch, e.location, (? - e.airdate) as age FROM tv_episodes AS e INNER JOIN tv_shows AS s ON (e.showid = s.indexer_id) "
            "WHERE s.subtitles = 1 AND e.subtitles NOT LIKE ? "
            + ("AND e.season != 0 ", "")[settings.SUBTITLES_INCLUDE_SPECIALS]
            # Rows without a season or episode number are invalid; the startup sanity check reports them.
            + "AND e.season IS NOT NULL AND e.episode IS NOT NULL "
            + "AND e.location != '' AND e.status IN ({}) ORDER BY age ASC".format(",".join(["?"] * len(Quality.DOWNLOADED))),
            [sc_now().toordinal(), wanted_languages(True), *Quality.DOWNLOADED],
        )

        if not sql_results:
            logger.info("No subtitles to download")
            self.amActive = False
            return

        for ep_to_sub in sql_results:
            ep_show_name = ep_to_sub["show_name"]
            ep_season = ep_to_sub["season"]
            ep_episode = ep_to_sub["episode"]
            ep_string = episode_num(ep_season, ep_episode) or episode_num(ep_season, ep_episode, numbering="absolute")
            ep_show_id = ep_to_sub["showid"]

            if not os.path.isfile(ep_to_sub["location"]):
                logger.debug(f"Episode file does not exist, cannot download subtitles for {ep_show_name} {ep_string}")
                continue

            if not needs_subtitles(ep_to_sub["subtitles"]):
                logger.debug(f"Episode already has all needed subtitles, skipping {ep_show_name} {ep_string}")
                continue

            try:
                lastsearched = datetime.datetime.strptime(ep_to_sub["lastsearch"], dateTimeFormat).replace(tzinfo=sc_timezone)
            except ValueError:
                # Attach tz; do not astimezone() epoch 0 (Windows localtime cannot represent it).
                lastsearched = datetime.datetime(1970, 1, 1, tzinfo=sc_timezone)

            try:
                if not force:
                    now = sc_now()
                    days = int(ep_to_sub["age"])
                    delay_time = datetime.timedelta(hours=8 if days < 10 else 7 * 24 if days < 30 else 30 * 24)

                    # Search every hour for the first 24 hours since aired, then every 8 hours until 10 days passes
                    # After 10 days, search every 7 days, after 30 days search once a month
                    # Will always try an episode regardless of age at least 2 times
                    if lastsearched + delay_time > now and int(ep_to_sub["searchcount"]) > 2 and days:
                        delta = dhm(lastsearched + delay_time - now)
                        logger.debug(f"Subtitle search for {ep_show_name} {ep_string} delayed for {delta}")
                        continue

                logger.info(f"Searching for missing subtitles of {ep_show_name} {ep_string}")

                show_object = Show.find(settings.show_list, int(ep_to_sub["showid"]))
                if not show_object:
                    logger.debug(f"Show with ID {ep_show_id} not found in the database")
                    continue

                episode_object = show_object.get_episode(ep_season, ep_episode)
                if not episode_object or isinstance(episode_object, str):
                    logger.debug(f"{ep_show_name} {ep_string} not found in the database")
                    continue

                try:
                    new_subtitles = episode_object.download_subtitles()
                except Exception as error:
                    # May be post-download (chmod/path) rather than a failed search
                    logger.error(f"Subtitle post-download failed for {ep_show_name} {ep_string}: {error}")
                    continue

                if new_subtitles:
                    logger.info(f"Downloaded {new_subtitles} subtitles for {ep_show_name} {ep_string}")

            except Exception as error:
                logger.error(f"Error while searching subtitles for {ep_show_name} {ep_string}. Error: {error}")
                continue

        logger.info("Finished checking for missed subtitles")
        self.amActive = False


def run_subs_extra_scripts(episode, subtitle, video, single=False, subtitle_path=None):
    for script_name in settings.SUBTITLES_EXTRA_SCRIPTS:
        script_cmd = [piece for piece in re.split("( |\\\".*?\\\"|'.*?')", script_name) if piece.strip()]
        script_cmd[0] = os.path.abspath(script_cmd[0])
        logger.debug(f"Absolute path to script: {script_cmd[0]}")

        resolved = subtitle_path or resolve_saved_subtitle_path(video, subtitle, None, single=single)
        if not resolved:
            logger.warning(f"Skipping extra subtitle script; could not locate sidecar for {video.name}")
            continue

        inner_cmd = script_cmd + [
            video.name,
            resolved,
            subtitle.language.opensubtitles,
            episode.show.name,
            str(episode.season),
            str(episode.episode),
            episode.name,
            str(episode.show.indexerid),
        ]

        # use subprocess to run the command and capture output
        logger.info(f"Executing command: {inner_cmd}")
        try:
            process = subprocess.Popen(
                inner_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=settings.DATA_DIR, universal_newlines=True
            )

            stdout, stderr = process.communicate()
            result = (stdout or stderr).strip()
            logger.debug(f"Script result: {result}")

        except Exception as error:
            logger.info(f"Unable to run subs_extra_script: {error}")


def refine_video(video, episode):
    # try to enrich video object using information in original filename
    if episode.release_name:
        try:
            guess_ep = subliminal.Episode.fromguess(episode.release_name, guessit(episode.release_name))
        except ValueError as error:
            logger.debug(f"Unable to guess episode from release name {episode.release_name!r}: {error}")
            guess_ep = None

        if guess_ep:
            for name in vars(guess_ep):
                if getattr(guess_ep, name) and not getattr(video, name):
                    setattr(video, name, getattr(guess_ep, name))

    # Fill video fields from the episode when guessit left them empty
    metadata_mapping = {
        "release_group": "release_group",
        "season": "season",
        "series": "show.name",
        "series_imdb_id": "show.imdb_id",
        "size": "file_size",
        "title": "name",
        "year": "show.startyear",
        "series_tvdb_id": "show.indexerid",
        "tvdb_id": "indexerid",
    }

    def get_attr_value(obj, name):
        value = None
        for attr in name.split("."):
            if not value:
                value = getattr(obj, attr, None)
            else:
                value = getattr(value, attr, None)

        return value

    for name in metadata_mapping:
        try:
            if (
                not getattr(video, name)
                and get_attr_value(episode, metadata_mapping[name])
                or episode.show.subtitles_sc_metadata
                and get_attr_value(episode, metadata_mapping[name])
            ):
                setattr(video, name, get_attr_value(episode, metadata_mapping[name]))
        except AttributeError:
            logger.debug("Unable to set {}.{} from episode.{} attribute".format(type(video), name, metadata_mapping[name]))

    # Set episode separately — video.episode is a read-only property in subliminal 2.x,
    # so we must set video.episodes (a list) instead.
    try:
        if episode.episode and (not video.episodes or episode.show.subtitles_sc_metadata):
            video.episodes = [episode.episode]
    except AttributeError:
        logger.debug("Unable to set {}.episodes from episode.episode attribute".format(type(video)))

    # Set quality from metadata
    status, quality = Quality.splitCompositeStatus(episode.status)
    if not video.source or episode.show.subtitles_sc_metadata:
        if quality & Quality.ANYHDTV:
            video.source = Quality.combinedQualityStrings.get(Quality.ANYHDTV)
        elif quality & Quality.ANYWEBDL:
            video.source = Quality.combinedQualityStrings.get(Quality.ANYWEBDL)
        elif quality & Quality.ANYBLURAY:
            video.source = Quality.combinedQualityStrings.get(Quality.ANYBLURAY)

    if not video.resolution or episode.show.subtitles_sc_metadata:
        if quality & (Quality.HDTV | Quality.HDWEBDL | Quality.HDBLURAY):
            video.resolution = "720p"
        elif quality & Quality.RAWHDTV:
            video.resolution = "1080i"
        elif quality & (Quality.FULLHDTV | Quality.FULLHDWEBDL | Quality.FULLHDBLURAY):
            video.resolution = "1080p"
        elif quality & (Quality.UHD_4K_TV | Quality.UHD_4K_WEBDL | Quality.UHD_4K_BLURAY):
            video.resolution = "4K"
        elif quality & (Quality.UHD_8K_TV | Quality.UHD_8K_WEBDL | Quality.UHD_8K_BLURAY):
            video.resolution = "8K"
