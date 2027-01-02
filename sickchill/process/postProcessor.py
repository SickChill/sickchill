import glob
import logging
import os
import re
import stat
import subprocess
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, List, Union

if TYPE_CHECKING:
    from processTV import ParseResult

    from sickchill.tv import TVShow

from guessit import guessit

import sickchill.helper.common
import sickchill.show.subtitles
from sickchill import adba, common, db, logger, notifiers, settings
from sickchill.helper import helpers
from sickchill.helper.common import SUBTITLE_EXTENSIONS, episode_num, get_extension, is_rar_file, remove_extension, replace_extension
from sickchill.helper.exceptions import EpisodeNotFoundException, EpisodePostProcessingFailedException, ShowDirectoryNotFoundException
from sickchill.helper.helpers import verify_freespace
from sickchill.process.name_parser.parser import InvalidNameException, InvalidShowException, NameParser
from sickchill.show import show_name_helpers
from sickchill.show.History import History
from sickchill.show.Show import Show

METHOD_COPY = "copy"
METHOD_MOVE = "move"
METHOD_HARDLINK = "hardlink"
METHOD_SYMLINK = "symlink"
METHOD_SYMLINK_REVERSED = "symlink_reversed"

PROCESS_METHODS = [METHOD_COPY, METHOD_MOVE, METHOD_HARDLINK, METHOD_SYMLINK, METHOD_SYMLINK_REVERSED]
SOURCE_PRESERVING_METHODS = frozenset({METHOD_COPY, METHOD_HARDLINK, METHOD_SYMLINK_REVERSED})


class PostProcessor(object):
    """
    A class which will process a media file according to the post processing settings in the config.
    """

    EXISTS_LARGER = 1
    EXISTS_SAME = 2
    EXISTS_SMALLER = 3
    DOESNT_EXIST = 4

    IGNORED_FILESTRINGS: ClassVar[list] = [".AppleDouble", ".DS_Store"]

    def __init__(self, directory, release_name=None, process_method=None, is_priority=None):
        """
        Creates a new post processor with the given file path and optionally an NZB name.

        directory: The path to the folder to be processed
        release_name: The name of the release which resulted in this file being downloaded (optional)
        """
        # absolute path to the folder that is being processed
        self.folder_path = os.path.dirname(os.path.abspath(directory))

        # full path to file
        self.directory = directory

        # file name only
        self.filename = os.path.basename(directory)

        # the name of the folder only
        self.folder_name = os.path.basename(self.folder_path)

        # name of the release that resulted in this folder
        self.release_name = release_name

        self.process_method = process_method if process_method else settings.PROCESS_METHOD

        self.in_history = False

        self.release_group = None

        self.is_proper = False

        self.is_priority = is_priority

        self.log = ""

        self.version = None

        self.anidbEpisode = None

        self.history = History()
        self.show = None

        # Set before every soft failure (``return False``) so processTV can surface it.
        self.failure_reason = ""

    def _log(self, message, level=logging.INFO):
        """
        A wrapper for the internal logger which also keeps track of messages and saves them to a string for later.

        :param message: The string to log (str)
        :param level: The log level to use (optional)
        """
        logger.log(level, message)
        self.log += message + "\n"

    def _fail(self, message, level=logging.WARNING):
        """Log a post-process failure reason and return False for ``process()``."""
        self.failure_reason = str(message)
        self._log(message, level)
        return False

    def _checkForExistingFile(self, existing_file):
        """
        Checks if a file exists already and if it does whether it's bigger or smaller than
        the file we are post-processing
        :param existing_file: The file to compare to
        :return:
            DOESNT_EXIST if the file doesn't exist
            EXISTS_LARGER if the file exists and is larger than the file we are post processing
            EXISTS_SMALLER if the file exists and is smaller than the file we are post processing
            EXISTS_SAME if the file exists and is the same size as the file we are post processing
        """

        if not existing_file:
            self._log(_("There is no existing file so there's no worries about replacing it"), logger.DEBUG)
            return PostProcessor.DOESNT_EXIST

        # if the new file exists, return the appropriate code depending on the size
        if os.path.isfile(existing_file):
            # see if it's bigger than our old file
            if os.path.getsize(existing_file) > os.path.getsize(self.directory):
                self._log(_("File {existing_file} is larger than {directory}").format(existing_file=existing_file, directory=self.directory), logger.DEBUG)
                return PostProcessor.EXISTS_LARGER

            elif os.path.getsize(existing_file) == os.path.getsize(self.directory):
                self._log(_("File {existing_file} is the same size as {directory}").format(existing_file=existing_file, directory=self.directory), logger.DEBUG)
                return PostProcessor.EXISTS_SAME

            else:
                self._log(_("File {existing_file} is smaller than {directory}").format(existing_file=existing_file, directory=self.directory), logger.DEBUG)
                return PostProcessor.EXISTS_SMALLER

        else:
            self._log(_("File {existing_file} doesn't exist so there's no worries about replacing it").format(existing_file=existing_file), logger.DEBUG)
            return PostProcessor.DOESNT_EXIST

    def list_associated_files(self, file_path, subtitles_only=False, subfolders=False, rename=False, delete_unwanted=True):
        """
        For a given file path searches for files with the same name but different extension and returns their absolute paths

        :param subtitles_only: only look for subtitles
        :param subfolders: check in subfolders
        :param rename: if we are looking for all files to rename
        :param file_path: The file to check for associated files
        :param delete_unwanted: when False, skip deleting disallowed associated files (copy/hardlink/symlink_reversed)
        :return: A list containing all files which are associated to the given file
        """

        if not file_path:
            return []

        file_path_list_to_allow = []
        file_path_list_to_delete = []

        if subfolders:
            base_name = Path(file_path).stem
        else:
            base_name = remove_extension(file_path)

        # don't strip it all and use cwd by accident
        if not base_name:
            return []

        path_file = Path(file_path)
        dirname = path_file.parent

        # subfolders are only checked in show folder, so names will always be exactly alike
        if subfolders:
            file_list = [str(found) for found in dirname.rglob(glob.escape(f"{path_file.stem}") + "*")]
        # this is called when PP, so we need to do the filename check case-insensitive
        else:
            file_list = [str(found) for found in dirname.glob(glob.escape(f"{path_file.stem}") + "*")]

        for associated_file_path in file_list:
            # Exclude the video file we are post-processing
            if os.path.abspath(associated_file_path) == os.path.abspath(file_path):
                continue

            # If this is a renaming action in the show folder, we don't need to check anything, just add it to the list
            if rename:
                file_path_list_to_allow.append(associated_file_path)
                continue

            # Exclude non-subtitle files with the 'subtitles_only' option
            if subtitles_only and not associated_file_path.endswith(tuple(SUBTITLE_EXTENSIONS)):
                continue

            # Exclude .rar files from associated list
            if is_rar_file(associated_file_path):
                continue

            # Define associated files (all, allowed, and non-allowed)
            if os.path.isfile(associated_file_path):
                # check if allowed or not during post-processing
                allowed_exts = {ext.strip().lstrip(".").lower() for ext in settings.ALLOWED_EXTENSIONS.split(",") if ext.strip()}
                file_ext = Path(associated_file_path).suffix.lstrip(".").lower()
                if settings.MOVE_ASSOCIATED_FILES and (not allowed_exts or file_ext in allowed_exts):
                    file_path_list_to_allow.append(associated_file_path)
                elif settings.DELETE_NON_ASSOCIATED_FILES and delete_unwanted:
                    file_path_list_to_delete.append(associated_file_path)

        if file_path_list_to_allow or file_path_list_to_delete:
            self._log(
                _("Found the following associated files for {file_path}: {allow_and_delete}").format(
                    file_path=file_path, allow_and_delete=file_path_list_to_allow + file_path_list_to_delete
                ),
                logger.DEBUG,
            )
            if file_path_list_to_delete:
                self._log(
                    _("Deleting non-allowed associated files for {file_path}: {file_path_list_to_delete}").format(
                        file_path=file_path, file_path_list_to_delete=file_path_list_to_delete
                    ),
                    logger.DEBUG,
                )
                # Delete all extensions the user doesn't allow
                self._delete(file_path_list_to_delete)
            if file_path_list_to_allow:
                self._log(
                    _("Allowing associated files for {file_path}: {file_path_list_to_allow}").format(
                        file_path=file_path, file_path_list_to_allow=file_path_list_to_allow
                    ),
                    logger.DEBUG,
                )
        else:
            self._log(_("No associated files for {file_path} were found during this pass").format(file_path=file_path), logger.DEBUG)

        return file_path_list_to_allow

    def _delete(self, file_path, associated_files=False):
        """
        Deletes the file and optionally all associated files.

        :param file_path: The file to delete
        :param associated_files: True to delete all files which differ only by extension, False to leave them
        """

        if not file_path:
            return

        # Check if file_path is a list, if not, make it one
        if not isinstance(file_path, list):
            file_list = [file_path]
        else:
            file_list = file_path

        # figure out which files we want to delete
        if associated_files:
            file_list += self.list_associated_files(file_path, subfolders=True)

        if not file_list:
            self._log(_("There were no files associated with {file_path}, not deleting anything").format(file_path=file_path), logger.DEBUG)
            return

        # delete the file and any other files which we want to delete
        for cur_file in file_list:
            if os.path.isfile(cur_file):
                self._log(_("Deleting file {cur_file}").format(cur_file=cur_file), logger.DEBUG)
                # check first the read-only attribute
                file_attribute = os.stat(cur_file)[0]
                if not file_attribute & stat.S_IWRITE:
                    # File is read-only, so make it writeable
                    self._log(_("Read only mode on file {cur_file} Will try to make it writeable").format(cur_file=cur_file), logger.DEBUG)
                    try:
                        os.chmod(cur_file, stat.S_IWRITE)
                    except Exception:
                        self._log(_("Cannot change permissions of {cur_file}").format(cur_file=cur_file), logger.WARNING)

                os.remove(cur_file)

                # do the library update for synoindex
                notifiers.synoindex_notifier.deleteFile(cur_file)

    def _combined_file_operation(self, file_path, new_path: str, new_base_name, associated_files=False, action=None, subtitles=False):
        """
        Performs a generic operation (move or copy) on a file. Can rename the file as well as change its location,
        and optionally move associated files too.

        :param file_path: The full path of the media file to act on
        :param new_path: Destination path where we want to move/copy the file to
        :param new_base_name: The base filename (no extension) to use during the copy. Use None to keep the same name.
        :param associated_files: Boolean, whether we should copy similarly-named files too
        :param action: function that takes an old path and new path and does an operation with them (move/copy)
        :param subtitles: Boolean, whether we should process subtitles too
        """

        if not action:
            self._log(_("Must provide an action for the combined file operation"), logger.ERROR)
            return

        file_list = [file_path]
        subfolders = os.path.normpath(os.path.dirname(file_path)) != os.path.normpath(settings.TV_DOWNLOAD_DIR)
        delete_unwanted = self.process_method not in SOURCE_PRESERVING_METHODS
        if associated_files:
            file_list += self.list_associated_files(file_path, subfolders=subfolders, delete_unwanted=delete_unwanted)
        elif subtitles:
            file_list += self.list_associated_files(file_path, subtitles_only=True, subfolders=subfolders, delete_unwanted=delete_unwanted)

        if not file_list:
            self._log(_("There were no files associated with {file_path}, not moving anything").format(file_path=file_path), logger.DEBUG)
            return

        # deal with all files
        for cur_file_path in file_list:
            path_current_file = Path(cur_file_path)
            cur_extension = get_extension(path_current_file)
            # check if file have subtitles language
            if cur_extension in SUBTITLE_EXTENSIONS and "." in path_current_file.stem:
                cur_lang = get_extension(path_current_file.with_suffix(""), lower=True)
                # pt_BR is a special case, subliminal does not handle it well
                if cur_lang == "pt-br":
                    cur_lang = "pt-BR"

                # Check that this is a valid subtitle language for this subtitle, and if so prepend the extension with it so it is retained
                cur_lang_name = sickchill.show.subtitles.from_code(cur_lang).name
                if new_base_name and cur_lang == "pt-BR" or cur_lang_name != "Undetermined":
                    cur_extension = f"{cur_lang}.{cur_extension}"

            # replace .nfo with .nfo-orig to avoid conflicts
            if cur_extension == "nfo" and settings.NFO_RENAME is True:
                cur_extension = "nfo-orig"

            # If new base name then convert name
            if new_base_name:
                new_filename = f"{new_base_name}.{cur_extension}"
            # if we're not renaming we still want to change extensions sometimes
            else:
                new_filename = os.path.basename(replace_extension(cur_file_path, cur_extension))

            if settings.SUBTITLES_DIR and cur_extension.endswith(tuple(SUBTITLE_EXTENSIONS)):
                subs_new_path = os.path.join(new_path, settings.SUBTITLES_DIR)
                dir_exists = helpers.makeDir(subs_new_path)
                if not dir_exists:
                    logger.exception(_("Unable to create subtitles folder {subs_new_path}").format(subs_new_path=subs_new_path))
                else:
                    helpers.chmodAsParent(subs_new_path)
                new_file_path = os.path.join(subs_new_path, new_filename)
            else:
                new_file_path = os.path.join(new_path, new_filename)

            action(cur_file_path, new_file_path)

    def _move(self, file_path, new_path, new_base_name, associated_files=False, subtitles=False):
        """
        Move file and set proper permissions

        :param file_path: The full path of the media file to move
        :param new_path: Destination path where we want to move the file to
        :param new_base_name: The base filename (no extension) to use during the move. Use None to keep the same name.
        :param associated_files: Boolean, whether we should move similarly-named files too
        """

        def _int_move(cur_file_path, new_file_path):
            self._log(_("Moving file from {cur_file_path} to {new_file_path}").format(cur_file_path=cur_file_path, new_file_path=new_file_path), logger.DEBUG)
            try:
                helpers.moveFile(cur_file_path, new_file_path)
                helpers.chmodAsParent(new_file_path)
            except (IOError, OSError) as error:
                self._log(
                    _("Unable to move file from {cur_file_path} to {new_file_path}: {error}").format(
                        cur_file_path=cur_file_path, new_file_path=new_file_path, error=error
                    ),
                    logger.ERROR,
                )
                raise

        self._combined_file_operation(file_path, new_path, new_base_name, associated_files, action=_int_move, subtitles=subtitles)

    def _copy(self, file_path, new_path, new_base_name, associated_files=False, subtitles=False):
        """
        Copy file and set proper permissions

        :param file_path: The full path of the media file to copy
        :param new_path: Destination path where we want to copy the file to
        :param new_base_name: The base filename (no extension) to use during the copy. Use None to keep the same name.
        :param associated_files: Boolean, whether we should copy similarly-named files too
        """

        def _int_copy(cur_file_path, new_file_path):
            self._log(_("Copying file from {cur_file_path} to {new_file_path}").format(cur_file_path=cur_file_path, new_file_path=new_file_path), logger.DEBUG)
            try:
                helpers.copyFile(cur_file_path, new_file_path)
                helpers.chmodAsParent(new_file_path)
            except (IOError, OSError) as error:
                self._log(
                    _("Unable to copy file from {cur_file_path} to {new_file_path}: {error}").format(
                        cur_file_path=cur_file_path, new_file_path=new_file_path, error=error
                    ),
                    logger.ERROR,
                )
                raise

        self._combined_file_operation(file_path, new_path, new_base_name, associated_files, action=_int_copy, subtitles=subtitles)

    def _hardlink(self, file_path, new_path, new_base_name, associated_files=False, subtitles=False):
        """
        Hardlink file and set proper permissions

        :param file_path: The full path of the media file to move
        :param new_path: Destination path where we want to create a hard linked file
        :param new_base_name: The base filename (no extension) to use during the link. Use None to keep the same name.
        :param associated_files: Boolean, whether we should move similarly-named files too
        """

        def _int_hard_link(cur_file_path, new_file_path):
            self._log(
                _("Hard linking file from {cur_file_path} to {new_file_path}").format(cur_file_path=cur_file_path, new_file_path=new_file_path), logger.DEBUG
            )
            try:
                helpers.hardlinkFile(cur_file_path, new_file_path)
                helpers.chmodAsParent(new_file_path)
            except (IOError, OSError) as error:
                self._log(
                    _("Unable to link file from {cur_file_path} to {new_file_path}: {error}").format(
                        cur_file_path=cur_file_path, new_file_path=new_file_path, error=error
                    ),
                    logger.ERROR,
                )
                raise

        self._combined_file_operation(file_path, new_path, new_base_name, associated_files, action=_int_hard_link, subtitles=subtitles)

    def _move_and_symlink(self, file_path, new_path, new_base_name, associated_files=False, subtitles=False):
        """
        Move file, symlink source location back to destination, and set proper permissions

        :param file_path: The full path of the media file to move
        :param new_path: Destination path where we want to move the file to create a symbolic link to
        :param new_base_name: The base filename (no extension) to use during the link. Use None to keep the same name.
        :param associated_files: Boolean, whether we should move similarly-named files too
        """

        def _int_move_and_sym_link(cur_file_path, new_file_path):
            self._log(
                _("Moving then symbolically linking file from {cur_file_path} to {new_file_path}").format(
                    cur_file_path=cur_file_path, new_file_path=new_file_path
                ),
                logger.DEBUG,
            )
            try:
                helpers.moveAndSymlinkFile(cur_file_path, new_file_path)
                helpers.chmodAsParent(new_file_path)
            except (IOError, OSError) as error:
                self._log(
                    _("Unable to link file from {cur_file_path} to {new_file_path}: {error}").format(
                        cur_file_path=cur_file_path, new_file_path=new_file_path, error=error
                    ),
                    logger.ERROR,
                )
                raise

        self._combined_file_operation(file_path, new_path, new_base_name, associated_files, action=_int_move_and_sym_link, subtitles=subtitles)

    def _symlink(self, file_path, new_path, new_base_name, associated_files=False, subtitles=False):
        """
        symlink destination to source location, and set proper permissions

        :param file_path: The full path of the media file to move
        :param new_path: Destination path where we want to move the file to create a symbolic link to
        :param new_base_name: The base filename (no extension) to use during the link. Use None to keep the same name.
        :param associated_files: Boolean, whether we should move similarly-named files too
        """

        def _int_sym_link(cur_file_path, new_file_path):
            self._log(
                _("Creating then symbolically linking file from {new_file_path} to {cur_file_path}").format(
                    cur_file_path=cur_file_path, new_file_path=new_file_path
                ),
                logger.DEBUG,
            )
            try:
                os.symlink(cur_file_path, new_file_path)
                helpers.chmodAsParent(cur_file_path)
            except (IOError, OSError) as error:
                self._log(
                    _("Unable to link file {cur_file_path} to {new_file_path}: {error}").format(
                        cur_file_path=cur_file_path, new_file_path=new_file_path, error=error
                    ),
                    logger.ERROR,
                )
                raise

        self._combined_file_operation(file_path, new_path, new_base_name, associated_files, action=_int_sym_link, subtitles=subtitles)

    def _history_lookup(self):
        """
        Look up the NZB name in the history and see if it contains a record for self.release

        :return: A (indexer_id, season, [], quality, version) tuple. The first two may be None if none were found.
        """

        to_return = (None, None, [], None, None)

        # if we don't have either of these then there's nothing to use to search the history for anyway
        if not self.release_name and not self.folder_name:
            self.in_history = False
            return to_return

        # make a list of possible names to use in the search
        names = []
        if self.release_name:
            names.append(self.release_name)
            no_extension = remove_extension(self.release_name)
            if no_extension not in names:
                names.append(no_extension)
        if self.folder_name:
            names.append(self.folder_name)

        # search the database for a possible match and return immediately if we find one
        main_db_con = db.DBConnection()
        for curName in names:
            search_name = re.sub(r"[.\- ]", "_", curName)
            sql_results = main_db_con.select(
                "SELECT showid, season, quality, version, resource FROM history WHERE resource LIKE ? AND (action % 100 = 4 OR action % 100 = 6)", [search_name]
            )

            if not sql_results:
                continue

            indexer_id = int(sql_results[0]["showid"])
            season = int(sql_results[0]["season"])
            quality = int(sql_results[0]["quality"])
            version = int(sql_results[0]["version"])

            if quality == common.Quality.UNKNOWN:
                quality = None

            show = Show.find(settings.show_list, indexer_id)

            self.in_history = True
            self.version = version
            to_return = (show, season, [], quality, version)

            qual_str = common.Quality.qualityStrings[quality] if quality is not None else quality
            result_name = show.name if show else "UNDEFINED"
            self._log(
                _("Found result in history for {result_name} - Season: {season} - Quality: {qual_str} - Version: {version}").format(
                    result_name=result_name, season=season, qual_str=qual_str, version=version
                ),
                logger.DEBUG,
            )

            return to_return

        self.in_history = False
        return to_return

    def _finalize(self, parse_result):
        """
        Store parse result if it is complete and final

        :param parse_result: Result of parsers
        """
        self.release_group = parse_result.release_group

        # remember whether it's a proper
        self.is_proper = helpers.release_name_has_proper_token(getattr(self, "directory", "")) or helpers.release_name_has_proper_token(
            parse_result.original_name
        )

        # if the result is complete then remember that for later
        # if the result is complete then set release name
        if (
            parse_result.series_name
            and ((parse_result.season_number is not None and parse_result.episode_numbers) or parse_result.air_date)
            and parse_result.release_group
        ):
            if not self.release_name:
                self.release_name = helpers.remove_non_release_groups(remove_extension(os.path.basename(parse_result.original_name)))
            tagged_name = self._proper_release_name()
            if tagged_name and helpers.release_name_has_proper_token(tagged_name) and not helpers.release_name_has_proper_token(self.release_name or ""):
                self.release_name = tagged_name

        else:
            logger.debug("Parse result not sufficient (all following have to be set). will not save release name")
            logger.debug(f"Parse result(series_name): {parse_result.series_name}")
            logger.debug(f"Parse result(season_number): {parse_result.season_number}")
            logger.debug(f"Parse result(episode_numbers): {parse_result.episode_numbers}")
            logger.debug(f" or Parse result(air_date): {parse_result.air_date}")
            logger.debug(f"Parse result(release_group): {parse_result.release_group}")

    def _analyze_name(self, name):
        """
        Takes a name and tries to figure out a show, season, and episode from it.

        :param name: A string which we want to analyze to determine show info from (str)

        :return: A (indexer_id, season, [episodes]) tuple. The first two may be None and episodes may be []
        if none were found.
        """

        to_return = (None, None, [], None, None)

        if not name:
            return to_return

        logger.debug(f"Analyzing name {name}")

        name = helpers.remove_non_release_groups(remove_extension(name))

        parse_result = guessit_findit(name)
        if not parse_result:
            return to_return

        # show object
        show = parse_result.show

        if parse_result.is_air_by_date:
            season = -1
            episodes = [parse_result.air_date]
        else:
            season = parse_result.season_number
            episodes = parse_result.episode_numbers

        to_return = (show, season, episodes, parse_result.quality, None)

        self._finalize(parse_result)
        return to_return

    @staticmethod
    def _build_anidb_episode(connection, file_path):
        """
        Look up anidb properties for an episode

        :param connection: anidb connection handler
        :param file_path: file to check
        :return: episode object
        """
        ep = adba.Episode(
            connection,
            file_path=Path(file_path),
            paramsF=["quality", "anidb_file_name", "crc32"],
            paramsA=["epno", "english_name", "short_name_list", "other_name", "synonym_list"],
        )

        return ep

    def _add_to_anidb_mylist(self, filePath):
        """
        Adds an episode to anidb mylist

        :param filePath: file to add to mylist
        """
        if helpers.set_up_anidb_connection():
            if not self.anidbEpisode:  # seems like we could parse the name before, now lets build the anidb object
                self.anidbEpisode = self._build_anidb_episode(settings.ADBA_CONNECTION, filePath)

            self._log(_("Adding the file to the anidb mylist"), logger.DEBUG)
            try:
                self.anidbEpisode.add_to_mylist(status=1)  # status = 1 sets the status of the file to "internal HDD"
            except Exception as error:
                self._log(f"exception msg: {error}")

    def _find_info(self):
        """
        For a given file try to find the showid, season, and episode.

        :return: A (show, season, episodes, quality, version) tuple
        """

        show = season = quality = version = None
        episodes: Union[List[int], List[datetime]] = []

        # try to look up the release in history
        attempt_list = [
            self._history_lookup,
            # try to analyze the release name
            lambda: self._analyze_name(self.release_name),
            # try to analyze the file name
            lambda: self._analyze_name(self.filename),
            # try to analyze the dir name
            lambda: self._analyze_name(self.folder_name),
            # try to analyze the file + dir names together
            lambda: self._analyze_name(self.directory),
            # try to analyze the dir + file name together as one name
            lambda: self._analyze_name(f"{self.folder_name} {self.filename}"),
        ]

        # attempt every possible method to get our info
        for cur_attempt in attempt_list:
            try:
                cur_show, cur_season, cur_episodes, cur_quality, cur_version = cur_attempt()
            except (InvalidNameException, InvalidShowException) as error:
                logger.debug(f"{error}")
                continue

            if not cur_show:
                continue
            else:
                show = cur_show

            if cur_quality and not (self.in_history and quality):
                quality = cur_quality

            # we only get current version for animes from history to prevent issues with old database entries
            if cur_version is not None:
                version = cur_version

            if cur_season is not None:
                season = cur_season
            if cur_episodes:
                episodes = cur_episodes

            # for air-by-date shows we need to look up the season/episode from database
            if season == -1 and show and episodes:
                self._log("Looks like this is an air-by-date or sports show, attempting to convert the date to season/episode", logger.DEBUG)

                try:
                    airdate = episodes[0].toordinal()
                except AttributeError:
                    airdate_value = episodes[0]
                    self._log(_("Could not convert to a valid airdate: {airdate_value}").format(airdate_value=airdate_value), logger.DEBUG)
                    episodes = []
                    continue

                main_db_con = db.DBConnection()
                # Ignore season 0 when searching for episode(Conflict between special and regular episode, same air date)
                sql_result = main_db_con.select(
                    "SELECT season, episode FROM tv_episodes WHERE showid = ? and indexer = ? and airdate = ? and season != 0",
                    [show.indexerid, show.indexer, airdate],
                )

                if sql_result:
                    season = int(sql_result[0]["season"])
                    episodes = [int(sql_result[0]["episode"])]
                else:
                    # Found no result, try with season 0
                    sql_result = main_db_con.select(
                        "SELECT season, episode FROM tv_episodes WHERE showid = ? and indexer = ? and airdate = ?", [show.indexerid, show.indexer, airdate]
                    )
                    if sql_result:
                        season = int(sql_result[0]["season"])
                        episodes = [int(sql_result[0]["episode"])]
                    else:
                        self._log(f"Unable to find episode with date {episodes[0]} for show {show.indexerid}, skipping", logger.DEBUG)
                        # we don't want to leave dates in the episode list if we couldn't convert them to real episode numbers
                        episodes = []
                        continue

            # if there's no season then we can hopefully just use 1 automatically
            elif season is None and show:
                main_db_con = db.DBConnection()
                total_seasons_sql_result = main_db_con.select(
                    "SELECT COUNT(DISTINCT season) as count FROM tv_episodes WHERE showid = ? and indexer = ? and season != 0", [show.indexerid, show.indexer]
                )
                if int(total_seasons_sql_result[0]["count"]) == 1 and season is None:
                    self._log(_("Don't have a season number, but this show appears to only have 1 season, setting season number to 1..."), logger.DEBUG)
                    season = 1

            if show and season and episodes:
                return show, season, episodes, quality, version

        return show, season, episodes, quality, version

    def _get_ep_obj(self, show, season, episodes):
        """
        Retrieve the TVEpisode object requested.

        :param show: The show object belonging to the show we want to process
        :param season: The season of the episode (int)
        :param episodes: A list of episodes to find (list of ints)

        :return: If the episode(s) can be found then a TVEpisode object with the correct related eps will
        be instantiated and returned. If the episode can't be found then None will be returned.
        """

        root_ep = None
        for cur_episode in episodes:
            self._log(f"Retrieving episode object for {episode_num(season, cur_episode)}", logger.DEBUG)

            # now that we've figured out which episode this file is just load it manually
            try:
                curEp = show.get_episode(season, cur_episode)
                if not curEp:
                    raise EpisodeNotFoundException()
            except EpisodeNotFoundException as error:
                parsed = ", ".join(episode_num(season, ep) or str(ep) for ep in episodes)
                missing = episode_num(season, cur_episode) or f"season {season} episode {cur_episode}"
                detail = _("Unable to create episode: {error}").format(error=error)
                self._log(detail, logger.DEBUG)
                kind = _("multi-ep file") if len(episodes) > 1 else _("file")
                raise EpisodePostProcessingFailedException(
                    _("Unable to post-process {kind}: missing {missing} (parsed episodes: {parsed}). {detail}").format(
                        kind=kind, missing=missing, parsed=parsed, detail=detail
                    )
                ) from error

            # associate all the episodes together under a single root episode
            if root_ep is None:
                root_ep = curEp
                root_ep.related_episodes = []
            elif curEp not in root_ep.related_episodes:
                root_ep.related_episodes.append(curEp)

        return root_ep

    def _get_quality(self, episode_object):
        """
        Determines the quality of the file that is being post processed, first by checking if it is directly
        available in the TVEpisode's status or otherwise by parsing through the data available.

        :param episode_object: The TVEpisode object related to the file we are post processing
        :return: A quality value found in common.Quality
        """

        # if there is a quality available in the status then we don't need to bother guessing from the filename
        if episode_object.status in common.Quality.SNATCHED + common.Quality.SNATCHED_PROPER + common.Quality.SNATCHED_BEST:
            ep_status_, ep_quality = common.Quality.splitCompositeStatus(episode_object.status)
            if ep_quality != common.Quality.UNKNOWN:
                self._log(_("The old status had a quality in it, using that: ") + common.Quality.qualityStrings[ep_quality], logger.DEBUG)
                return ep_quality

        # release name is the most reliable if it exists, followed by folder name and lastly file name
        name_list = [self.release_name, self.folder_name, self.filename]

        # search all possible names for our new quality, in case the file or dir doesn't have it
        for cur_name in name_list:
            # some stuff might be None at this point still
            if not cur_name:
                continue

            ep_quality = common.Quality.nameQuality(cur_name, episode_object.show.is_anime)
            self._log(f"Looking up quality for name {cur_name}, got {common.Quality.qualityStrings[ep_quality]}", logger.DEBUG)

            # if we find a good one then use it
            if ep_quality != common.Quality.UNKNOWN:
                logger.debug(f"{cur_name} looks like it has quality {common.Quality.qualityStrings[ep_quality]}, using that")
                return ep_quality

        # Try getting quality from the episode (snatched) status
        if episode_object.status in common.Quality.SNATCHED + common.Quality.SNATCHED_PROPER + common.Quality.SNATCHED_BEST:
            ep_status_, ep_quality = common.Quality.splitCompositeStatus(episode_object.status)
            if ep_quality != common.Quality.UNKNOWN:
                self._log(f"The old status had a quality in it, using that: {common.Quality.qualityStrings[ep_quality]}", logger.DEBUG)
                return ep_quality

        # Try guessing quality from the file name
        ep_quality = common.Quality.nameQuality(self.directory)
        self._log(f"Guessing quality for name {self.filename}, got {common.Quality.qualityStrings[ep_quality]}", logger.DEBUG)
        if ep_quality != common.Quality.UNKNOWN:
            logger.debug(f"{self.filename} looks like it has quality {common.Quality.qualityStrings[ep_quality]}, using that")
            return ep_quality

        return ep_quality

    def _run_extra_scripts(self, episode_object):
        """
        Executes any extra scripts defined in the config.

        :param episode_object: The object to use when calling the extra script
        """

        if not settings.EXTRA_SCRIPTS:
            return

        for curScriptName in settings.EXTRA_SCRIPTS:
            # generate a safe command line string to execute the script and provide all the parameters
            script_cmd = [piece for piece in re.split(r'(\'.*?\'|".*?"| )', curScriptName) if piece.strip()]
            script_cmd[0] = os.path.abspath(script_cmd[0])
            self._log(f"Absolute path to script: {script_cmd[0]}", logger.DEBUG)

            script_cmd += [
                episode_object.location,
                self.directory,
                str(episode_object.show.indexerid),
                str(episode_object.season),
                str(episode_object.episode),
                str(episode_object.airdate),
            ]

            # use subprocess to run the command and capture output
            self._log(f"Executing command: {script_cmd}")
            try:
                p = subprocess.Popen(
                    script_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=settings.DATA_DIR, universal_newlines=True
                )
                out, err = p.communicate()

                self._log(_("Script result: {out}").format(out=(out or err).strip()), logger.DEBUG)

            except Exception as error:
                self._log(f"Unable to run extra_script: {error}")

    def _is_priority(self, episode_object, new_ep_quality):
        """
        Determines if the episode is a priority download or not (if it is expected). Episodes which are expected
        (snatched) or larger than the existing episode are priority, others are not.

        :param episode_object: The TVEpisode object in question
        :param new_ep_quality: The quality of the episode that is being processed
        :return: True if the episode is priority, False otherwise.
        """

        if self.is_priority:
            return True

        old_ep_status_, old_ep_quality = common.Quality.splitCompositeStatus(episode_object.status)
        allowed_qualities, preferred_qualities = common.Quality.splitQuality(int(episode_object.show.quality))
        final_qualities = preferred_qualities or allowed_qualities
        existing_is_final = old_ep_quality in final_qualities

        # A snatched episode is the download SickChill asked for, including the first copy of a final quality.
        if episode_object.status in common.Quality.SNATCHED + common.Quality.SNATCHED_PROPER + common.Quality.SNATCHED_BEST:
            self._log("SC snatched this episode and it is not processed before", logger.DEBUG)
            return True

        # if SC downloaded this on purpose we likely have a priority download
        if self.in_history:
            # A finished quality stays finished unless this file is a same-or-higher-quality correction.
            if existing_is_final:
                if self._proper_can_replace(new_ep_quality, old_ep_quality):
                    self._log(_("SC snatched this episode and it is a proper so I'm marking it as priority"), logger.DEBUG)
                    return True
                return False

            # if it's in history, we only want it if the new quality is higher or if it's a proper of equal or higher quality
            if new_ep_quality > old_ep_quality and new_ep_quality != common.Quality.UNKNOWN:
                self._log("SC snatched this episode and it is a higher quality so I'm marking it as priority", logger.DEBUG)
                return True

            if self.is_proper and new_ep_quality >= old_ep_quality and new_ep_quality != common.Quality.UNKNOWN:
                self._log(_("SC snatched this episode and it is a proper of equal or higher quality so I'm marking it as priority"), logger.DEBUG)
                return True

            return False

        if existing_is_final:
            if self._proper_can_replace(new_ep_quality, old_ep_quality):
                self._log(_("This was manually downloaded but it appears to be a proper so I'm marking it as priority"), logger.DEBUG)
                return True
            return False

        # if the user downloaded it manually and it's higher quality than the existing episode then it's priority
        if new_ep_quality > old_ep_quality and new_ep_quality != common.Quality.UNKNOWN:
            self._log(_("This was manually downloaded but it appears to be better quality than what we have so I'm marking it as priority"), logger.DEBUG)
            return True

        # if the user downloaded it manually and it appears to be a PROPER/REPACK then it's priority
        if self.is_proper and new_ep_quality >= old_ep_quality and new_ep_quality != common.Quality.UNKNOWN:
            self._log(_("This was manually downloaded but it appears to be a proper so I'm marking it as priority"), logger.DEBUG)
            return True

        return False

    def _proper_can_replace(self, new_ep_quality, old_ep_quality):
        """A tagged correction may replace only when its quality is known and not lower."""
        return self.is_proper and new_ep_quality != common.Quality.UNKNOWN and old_ep_quality != common.Quality.UNKNOWN and new_ep_quality >= old_ep_quality

    def _proper_release_name(self):
        """Use the file, release, or parent-folder name that carries the correction tag."""
        for name in (self.release_name, self.filename, getattr(self, "folder_name", "")):
            if name and helpers.release_name_has_proper_token(name):
                return name
        return self.release_name or self.filename

    def process(self):
        """
        Post-process a given file

        :return: True on success, False on failure
        """

        self.failure_reason = ""
        self._log(_("Processing {directory} ({release_name})").format(directory=self.directory, release_name=self.release_name))

        if os.path.isdir(self.directory):
            return self._fail(_("File {directory} seems to be a directory").format(directory=self.directory))

        if not os.path.exists(self.directory):
            return self._fail(_("File {directory} doesn't exist, did unrar fail?").format(directory=self.directory))

        for ignore_file in self.IGNORED_FILESTRINGS:
            if ignore_file in self.directory:
                return self._fail(_("File {directory} is ignored type, skipping").format(directory=self.directory))

        # reset per-file stuff
        self.in_history = False

        # reset the anidb episode object
        self.anidbEpisode = None

        # try to find the file info
        (show, season, episodes, quality, version) = self._find_info()
        if not show:
            message = _("This show isn't in your list, you need to add it to SC before post-processing an episode")
            self._log(message)
            raise EpisodePostProcessingFailedException(message)
        elif season is None or not episodes:
            return self._fail(_("Not enough information to determine what episode this is. Quitting post-processing"))

        # retrieve/create the corresponding TVEpisode objects
        episode_object = self._get_ep_obj(show, season, episodes)
        self.show = episode_object.show
        old_ep_status_, old_ep_quality = common.Quality.splitCompositeStatus(episode_object.status)
        self._log(_("Processing as - {pretty_name}").format(pretty_name=episode_object.pretty_name))

        # get the quality of the episode we're processing
        if quality and common.Quality.qualityStrings[quality] != "Unknown":
            self._log(_("Snatch history had a quality in it, using that: ") + common.Quality.qualityStrings[quality], logger.DEBUG)
            new_ep_quality = quality
        else:
            new_ep_quality = self._get_quality(episode_object)

        new_quality_string = common.Quality.qualityStrings[new_ep_quality]
        logger.debug(_("Quality of the episode we're processing: {new_quality_string}").format(new_quality_string=new_quality_string))

        # see if this is a priority download (is it snatched, in history, PROPER, or BEST)
        priority_download = self._is_priority(episode_object, new_ep_quality)
        self._log(_("Is ep a priority download: ") + str(priority_download), logger.DEBUG)

        # get the version of the episode we're processing
        if version:
            self._log(_("Snatch history had a version in it, using that: v") + str(version), logger.DEBUG)
            new_ep_version = version
        else:
            new_ep_version = -1

        # check for an existing file
        existing_file_status = self._checkForExistingFile(episode_object.location)

        if not priority_download:
            if existing_file_status != PostProcessor.DOESNT_EXIST:
                allowed_qualities, preferred_qualities = common.Quality.splitQuality(int(show.quality))
                final_qualities = preferred_qualities or allowed_qualities
                # Equal-size success must not hide a file that cannot replace a final quality.
                blocked_final = old_ep_quality in final_qualities and not self._proper_can_replace(new_ep_quality, old_ep_quality)
                if blocked_final and (self.is_proper or (new_ep_quality > old_ep_quality and new_ep_quality != common.Quality.UNKNOWN)):
                    return self._fail(_("File exists and the current quality is already final, marking it unsafe to replace"))

            if existing_file_status == PostProcessor.EXISTS_SAME:
                self._log("File exists and new file is same size, pretending we did something")
                return True

            if existing_file_status != PostProcessor.DOESNT_EXIST:
                allowed_qualities, preferred_qualities = common.Quality.splitQuality(int(show.quality))
                final_qualities = preferred_qualities or allowed_qualities
                # A finished episode is not replaced by a non-priority download, even by a higher Preferred quality.
                if old_ep_quality in final_qualities and not self._proper_can_replace(new_ep_quality, old_ep_quality):
                    return self._fail(_("File exists and the current quality is already final, marking it unsafe to replace"))

            if new_ep_quality <= old_ep_quality != common.Quality.UNKNOWN and existing_file_status != PostProcessor.DOESNT_EXIST:
                if self._proper_can_replace(new_ep_quality, old_ep_quality):
                    self._log(_("New file is a proper/repack, marking it safe to replace"))
                else:
                    allowed_qualities_, preferred_qualities = common.Quality.splitQuality(int(show.quality))
                    if new_ep_quality not in preferred_qualities:
                        return self._fail(_("File exists and new file quality is not in a preferred quality list, marking it unsafe to replace"))

            # Check if the processed file season is already in our indexer. If not, the file is most probably mislabled/fake and will be skipped
            # Only proceed if the file season is > 0
            if int(episode_object.season) > 0:
                main_db_con = db.DBConnection()
                max_season = main_db_con.select(
                    "SELECT MAX(season) as last_season FROM tv_episodes WHERE showid = ? and indexer = ?", [show.indexerid, show.indexer]
                )

                if not isinstance(max_season[0]["last_season"], int) or max_season[0]["last_season"] < 0:
                    return self._fail(
                        f"File has season {episode_object.season}, while the database does not have any known seasons yet. "
                        "Try forcing a full update on the show and process this file again. "
                        "The file may be incorrectly labeled or fake, aborting."
                    )

                # If the file season (episode_object.season) is bigger than the indexer season (max_season[0][0]), skip the file
                newest_season = max_season[0]["last_season"]
                episode_season = episode_object.season
                if int(episode_season) > newest_season:
                    return self._fail(
                        _(
                            "File has season {episode_season}, while the indexer is on season {newest_season}. "
                            "Try forcing a full update on the show and process this file again. "
                            "The file may be incorrectly labeled or fake, aborting."
                        ).format(episode_season=episode_season, newest_season=newest_season)
                    )

        # if the file is priority then we're going to replace it even if it exists
        else:
            self._log(_("This download is marked a priority download so I'm going to replace an existing file if I find one"))

        # try to find out if we have enough space to perform the copy or move action.
        if settings.USE_FREE_SPACE_CHECK:
            if not helpers.is_file_locked(self.directory):
                if not verify_freespace(
                    self.directory, episode_object.show.get_location, [episode_object] + episode_object.related_episodes, method=self.process_method
                ):
                    return self._fail(_("Not enough disk space to continue processing, exiting"), logger.WARNING)
            else:
                self._log(_("Unable to determine needed file space as the source file is locked for access"))

        episodes = [episode_object] + episode_object.related_episodes
        created_show_dir = False
        previous_download_state = [
            {
                "episode": cur_ep,
                "release_name": cur_ep.release_name,
                "release_group": cur_ep.release_group,
                "is_proper": cur_ep.is_proper,
                "status": cur_ep.status,
                "subtitles": cur_ep.subtitles,
                "subtitles_searchcount": cur_ep.subtitles_searchcount,
                "subtitles_lastsearch": cur_ep.subtitles_lastsearch,
                "version": cur_ep.version,
                "location": cur_ep.location,
            }
            for cur_ep in episodes
        ]

        for cur_ep in episodes:
            with cur_ep.lock:
                if self.release_name:
                    self._log(_("Found release name ") + self.release_name, logger.DEBUG)
                    cur_ep.release_name = self.release_name
                elif self.filename:
                    # If we can't get the release name we expect, save the original release name instead
                    self._log(_("Using original release name ") + self.filename, logger.DEBUG)
                    cur_ep.release_name = self.filename
                else:
                    cur_ep.release_name = ""

                # Quality must be on the ep before proper_path/naming (same as before)
                cur_ep.status = common.Quality.compositeStatus(common.DOWNLOADED, new_ep_quality)
                cur_ep.subtitles = ""
                cur_ep.subtitles_searchcount = 0
                cur_ep.subtitles_lastsearch = "0001-01-01 00:00:00"
                cur_ep.is_proper = self.is_proper
                cur_ep.version = new_ep_version
                cur_ep.release_group = self.release_group or ""
                # Do not call get_sql() here — no SQLite across / before the media move

        release_name = show_name_helpers.determine_release_name(self.folder_path, self.release_name)
        if not release_name:
            self._log(_("Warning: Couldn't find release in snatch history"), logger.INFO)

        # find the destination folder
        try:
            # proper_path runs before the download is moved; point scene-quality codec at the source file.
            episode_object._naming_media_file = self.directory
            proper_path = episode_object.proper_path()
            proper_absolute_path = os.path.join(episode_object.show.location, proper_path)
            dest_path = os.path.dirname(proper_absolute_path)
        except ShowDirectoryNotFoundException:
            raise EpisodePostProcessingFailedException(_("Unable to post-process an episode if the show dir doesn't exist, quitting"))
        finally:
            episode_object._naming_media_file = None

        self._log(_("Destination folder for this episode: ") + dest_path, logger.DEBUG)

        # figure out the base name of the resulting episode file
        if settings.RENAME_EPISODES:
            old_path = Path(str(self.filename))
            orig_extension = old_path.suffix
            new_base_name = os.path.basename(proper_path)
            new_filename = f"{new_base_name}{orig_extension}"
        else:
            new_base_name = None
            new_filename = self.filename

        for cur_ep in episodes:
            try:
                self._delete(cur_ep.location, associated_files=True)
                if cur_ep.location:
                    helpers.delete_empty_folders(os.path.dirname(cur_ep.location), keep_dir=episode_object.show.get_location)
            except (OSError, IOError):
                for saved in previous_download_state:
                    failed_ep = saved["episode"]
                    with failed_ep.lock:
                        failed_ep.release_name = saved["release_name"]
                        failed_ep.release_group = saved["release_group"]
                        failed_ep.is_proper = saved["is_proper"]
                        failed_ep.status = saved["status"]
                        failed_ep.subtitles = saved["subtitles"]
                        failed_ep.subtitles_searchcount = saved["subtitles_searchcount"]
                        failed_ep.subtitles_lastsearch = saved["subtitles_lastsearch"]
                        failed_ep.version = saved["version"]
                        old_location = saved["location"]
                        failed_ep.location = old_location if old_location and os.path.isfile(old_location) else ""
                raise EpisodePostProcessingFailedException(_("Unable to delete the existing files"))

        if not os.path.isdir(episode_object.show.get_location) and settings.CREATE_MISSING_SHOW_DIRS:
            self._log(_("Show directory doesn't exist, creating it"), logger.DEBUG)
            try:
                os.mkdir(episode_object.show.get_location)
                helpers.chmodAsParent(episode_object.show.get_location)
                notifiers.synoindex_notifier.addFolder(episode_object.show.get_location)
                created_show_dir = True
            except (OSError, IOError):
                raise EpisodePostProcessingFailedException(_("Unable to create the show directory: ") + episode_object.show.get_location)

        helpers.make_dirs(dest_path)

        if episode_object.show.is_anime and settings.ANIDB_USE_MYLIST:
            self._add_to_anidb_mylist(self.directory)

        try:
            if self.process_method == METHOD_COPY:
                if helpers.is_file_locked(self.directory):
                    raise EpisodePostProcessingFailedException(_("File is locked for reading"))
                self._copy(self.directory, dest_path, new_base_name, settings.MOVE_ASSOCIATED_FILES, settings.USE_SUBTITLES and episode_object.show.subtitles)
            elif self.process_method == METHOD_MOVE:
                if helpers.is_file_locked(self.directory, True):
                    raise EpisodePostProcessingFailedException(_("File is locked for reading/writing"))
                self._move(self.directory, dest_path, new_base_name, settings.MOVE_ASSOCIATED_FILES, settings.USE_SUBTITLES and episode_object.show.subtitles)
            elif self.process_method == METHOD_HARDLINK:
                self._hardlink(
                    self.directory, dest_path, new_base_name, settings.MOVE_ASSOCIATED_FILES, settings.USE_SUBTITLES and episode_object.show.subtitles
                )
            elif self.process_method == METHOD_SYMLINK:
                if helpers.is_file_locked(self.directory, True):
                    raise EpisodePostProcessingFailedException(_("File is locked for reading/writing"))
                self._move_and_symlink(
                    self.directory, dest_path, new_base_name, settings.MOVE_ASSOCIATED_FILES, settings.USE_SUBTITLES and episode_object.show.subtitles
                )
            elif self.process_method == METHOD_SYMLINK_REVERSED:
                self._symlink(
                    self.directory, dest_path, new_base_name, settings.MOVE_ASSOCIATED_FILES, settings.USE_SUBTITLES and episode_object.show.subtitles
                )
            else:
                logger.exception(_("Unknown process method: ") + str(self.process_method))
                raise EpisodePostProcessingFailedException(_("Unable to move the files to their new home"))
        except (OSError, IOError):
            raise EpisodePostProcessingFailedException(_("Unable to move the files to their new home"))

        # Phase 3: short DB commit. Files stay where IO left them if this fails — operator must fix DB.
        sql_l = []
        new_location = os.path.join(dest_path, new_filename)

        try:
            for cur_ep in episodes:
                with cur_ep.lock:
                    cur_ep.location = new_location
                    # get_sql() returns one mass_action unit: [statement, params]. Append — do not extend
                    sql = cur_ep.get_sql()
                    if sql:
                        sql_l.append(sql)

            if sql_l:
                main_db_con = db.DBConnection()
                main_db_con.mass_action(sql_l)
        except Exception as error:
            self._log(
                _(
                    "ERROR: Database update failed after media was already processed. "
                    "Files were left as-is (source={source}, destination={destination}). "
                    "Fix the database problem, then reconcile paths manually. Error: {error}"
                ).format(source=self.directory, destination=new_location, error=error),
                logger.ERROR,
            )
            raise EpisodePostProcessingFailedException(_("Database update failed after media IO; files left in place: {error}").format(error=error))

        if release_name:
            self.history.log_success(release_name)

        if created_show_dir:
            try:
                episode_object.show.write_metadata(True, fetch_images=False)
            except Exception:
                logger.info(_("Could not create show metadata after creating show directory. Continuing..."))

        if settings.USE_SUBTITLES and episode_object.show.subtitles:
            for cur_ep in episodes:
                if cur_ep.season != 0 or settings.SUBTITLES_INCLUDE_SPECIALS:
                    try:
                        cur_ep.refresh_subtitles()
                        cur_ep.download_subtitles()
                    except Exception as error:
                        logger.info(f"Subtitle download after post-process failed for {cur_ep.pretty_name}: {error}")

        episode_object.airdate_modify_stamp()

        if settings.USE_ICACLS and os.name == "nt":
            os.popen(f'icacls "{episode_object.location}"* /reset /T')

        try:
            episode_object.create_meta_files()
        except Exception:
            logger.info(_("Could not create/update meta files. Continuing with postProcessing..."))

        history_resource = self.directory
        if self.is_proper and self.release_name and helpers.release_name_has_proper_token(self.release_name):
            history_resource = self.release_name
        self.history.log_download(episode_object, history_resource, new_ep_quality, self.release_group, new_ep_version)

        # If any notification fails, don't stop postProcessor
        try:
            notifiers.notify_download(f"{episode_object.pretty_name} - {new_quality_string}")
            notifiers.kodi_notifier.update_library(episode_object.show.name)
            notifiers.plex_notifier.update_library(episode_object)
            notifiers.emby_notifier.update_library(episode_object.show)
            notifiers.jellyfin_notifier.update_library(episode_object.show)
            notifiers.synoindex_notifier.addFile(episode_object.location)
            notifiers.pytivo_notifier.update_library(episode_object)
            notifiers.trakt_notifier.update_library(episode_object)
        except Exception:
            logger.info(_("Some notifications could not be sent. Continuing with postProcessing..."))

        self._run_extra_scripts(episode_object)

        # If any notification fails, don't stop postProcessor
        try:
            notifiers.email_notifier.notify_postprocess(f"{episode_object.pretty_name} - {new_quality_string}")
        except Exception:
            logger.info(_("Some notifications could not be sent. Finishing postProcessing..."))

        return True


_EXPLICIT_EPISODE = re.compile(r"(?i)(?:s\d{1,2}[. _-]*e\d{1,3}|\d{1,2}x\d{2})")


def _guess_title(guess):
    title = guess.get("title") if guess else None
    if isinstance(title, list):
        title = " ".join(str(part) for part in title)
    return title or ""


def _guess_has_usable_episode(name, guess, show):
    """Season/episode, an air date, or an anime absolute number that guessit did not invent."""
    if not guess or show is None:
        return False
    if guess.get("date") and not (guess.get("season") and guess.get("episode")):
        return True
    if show.is_anime and guess.get("absolute_episode"):
        return True
    if guess.get("season") and guess.get("episode"):
        # Bare numbers like 102 are absolute episodes for anime, not S01E02.
        return (not show.is_anime) or _EXPLICIT_EPISODE.search(name or "") is not None
    return False


def _parser_has_usable_episode(parsed):
    """Season and episode, an air date, or an anime absolute number from the release."""
    if not parsed or parsed.show is None or not parsed.series_name:
        return False
    has_season_ep = parsed.season_number is not None and bool(parsed.episode_numbers)
    if parsed.air_date and not has_season_ep:
        return True
    # Numbering conversion can add an absolute number to a normal SxxExx match.
    # That is not an absolute-numbered release.
    regex_names = parsed.which_regex or []
    if parsed.show.is_anime and parsed.ab_episode_numbers and any("anime" in regex_name for regex_name in regex_names):
        return True
    if has_season_ep:
        return (not parsed.show.is_anime) or _EXPLICIT_EPISODE.search(parsed.original_name or "") is not None
    return False


def _guess_part(value):
    if isinstance(value, list):
        value = value[0] if len(value) == 1 else None
    if value is None:
        return ""
    return str(value).strip()


def _show_from_guess(guess):
    """Match country and year onto the title before the bare title.

    guessit splits ``Dig.2026`` into a title and a year, and ``Show.US`` into a title
    and a country. The bare title can uniquely match a different show.
    """
    title = _guess_title(guess)
    if not title:
        return None
    year = _guess_part(guess.get("year") if guess else None)
    country = _guess_part(guess.get("country") if guess else None)
    candidates = []
    qualified = " ".join(part for part in (title, country, year) if part)
    if qualified != title:
        candidates.append(qualified)
    if year:
        candidates.append(f"{title} {year}")
    if country:
        candidates.append(f"{title} {country}")
    candidates.append(title)

    seen = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        show = helpers.get_show(candidate)
        if show:
            return show
    return None


def _parse_release(name, show=None):
    try:
        parser = NameParser(show_object=show) if show else NameParser()
        return parser.parse(name, cache_result=False)
    except (InvalidNameException, InvalidShowException) as error:
        logger.debug(f"Could not properly parse a show and episode from [{name}]: {error}")
        return None


def guessit_findit(name: str) -> Union["ParseResult", None]:
    logger.debug(f"Trying a new way to verify if we can parse this file; {name}")

    parsed = _parse_release(name)
    if parsed and parsed.series_name and parsed.show and _parser_has_usable_episode(parsed):
        logger.debug(f"regex matched show {parsed.show.name}")
        return parsed

    try:
        guess = guessit(name, {"type": "episode"})
    except Exception:
        guess = {}

    show: "TVShow" = _show_from_guess(guess)
    if _guess_has_usable_episode(name, guess, show):
        try:
            guessed = NameParser(show_object=show).result_from_guess(name, guess, show)
            if guessed:
                logger.debug(f"guessit fallback matched show {show.name}")
                return guessed
        except (InvalidNameException, InvalidShowException) as error:
            logger.debug(f"Sorry, guessit failed to parse {show.name}: {name} Error: {error} ... continuing with the old way")

    # An unknown show uses both regex lists, and a normal pattern can claim an anime
    # absolute number. Parse again with the show's own list once the show is known.
    if show is not None and (parsed is None or (parsed.show and parsed.show.is_anime)):
        scoped = _parse_release(name, show)
        if scoped and scoped.show:
            logger.debug(f"regex matched show {scoped.show.name}")
            return scoped

    if parsed and parsed.show:
        logger.debug(f"regex matched show {parsed.show.name}")
    return parsed
