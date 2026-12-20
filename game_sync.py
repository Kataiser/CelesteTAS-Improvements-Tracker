import argparse
import base64
import functools
import gzip
import io
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import time
import zipfile
import zlib
from pathlib import Path
from typing import Optional, Union

import dateutil.parser
import niquests
import orjson
import sentry_sdk
from deepdiff import DeepDiff

import db
import gen_token
import main
import utils
import validation
from utils import plural


def run_syncs():
    global log, game_sync_hash
    start_time = time.time()
    log = main.create_logger('game_sync')
    db.misc.set('last_game_sync_start_time', int(start_time))

    parser = argparse.ArgumentParser()
    parser.add_argument('project', help="Only sync test a specific project (ID or name, use quotes if need be)", nargs='?')
    parser.add_argument('--file', help="Test a specific file only")
    parser.add_argument('--all', action='store_true', help="Run all sync checks", default=False)
    parser.add_argument('--safe', action='store_true', help="Disable database writes", default=False)
    parser.add_argument('--no_updates', action='store_true', help="Disable mod updates", default=False)
    cli_project = parser.parse_args().project
    force_file = parser.parse_args().file
    force_run_all = parser.parse_args().all
    safe = parser.parse_args().safe
    no_updates = parser.parse_args().no_updates
    utils.init_sentry('game_sync', safe)

    try:
        everest_update_to_stable()
    except Exception:
        log_error()

    with open('game_sync.py', 'rb') as game_sync_py:
        game_sync_hash = zlib.adler32(game_sync_py.read())

    if cli_project:
        if cli_project.isdigit():
            log.info(f"Running sync test for project ID {cli_project} only")
            test_project_ids = (int(cli_project),)
        else:
            test_project_ids = [int(p['project_id']) for p in db.projects.get_by_name_or_id(cli_project)]
            log.info(f"Running sync test for project ID{plural(test_project_ids)} {test_project_ids} only")
    else:
        projects = db.projects.dict()
        test_project_ids = []

        for project_id in sorted(projects, key=lambda x: projects[x]['last_commit_time'], reverse=True):
            project = projects[project_id]

            if project['do_run_validation'] and db.path_caches.get(project_id):
                test_project_ids.append(project_id)

        all_sync_tests = {project_id: projects[project_id]['name'] for project_id in test_project_ids}
        log.info(f"Running all sync tests: {all_sync_tests} (forcing all: {force_run_all})")

    try:
        for project_id in test_project_ids:
            sync_test(project_id, cli_project or force_run_all, force_file, safe, not no_updates)
    except Exception:
        log_error()
        close_game()
        post_cleanup()
        raise

    post_cleanup()
    elapsed_time = time.time() - start_time
    log.info(f"All sync checks time: {format_elapsed_time(elapsed_time)}")
    sentry_sdk.metrics.distribution('sync-all_checks_total_time', elapsed_time)


def sync_test(project_id: int, force: bool, force_file: str | None, safe_mode: bool = False, do_mod_updates: bool = True):
    global sleep_scale, sentry_attributes
    start_time = time.time()
    current_log = io.StringIO()
    stream_handler = logging.StreamHandler(current_log)
    stream_handler.setFormatter(logging.Formatter('%(asctime)s:%(levelname)s: %(message)s'))
    log.addHandler(stream_handler)

    project = db.projects.get(project_id)

    if not project['do_run_validation'] and not force:
        log.info(f"Abandoning sync test for project \"{project['name']}\" due to it now being disabled")
        consider_disabling_after_inactivity(project, time.time(), True)
        return

    log.info(f"Considering sync check for project: {project['name']} ({project_id})")
    sentry_attributes = {'project_id': project_id, 'safe_mode': safe_mode, 'force': force, 'force_file': force_file}
    mods = project['mods']
    repo = project['repo']
    previous_desyncs = project['desyncs']
    prev_environment_state = project['sync_environment_state']
    filetimes = {}
    desyncs = []
    mods_to_load = set(mods)
    mods_to_load |= {'CelesteTAS', 'SpeedrunTool', 'HelperTestMapHider'}
    files_timed = 0
    queued_update_commits = []
    crash_logs_data = {}
    crash_logs_dir = game_dir() / 'CrashLogs'
    get_mod_dependencies.cache_clear()

    if safe_mode:
        log.info("Safe mode enabled (no DB writes or GitHub commits)")
        db.writes_enabled = False

    for mod in mods:
        mods_to_load |= get_mod_dependencies(mod)

    main.generate_request_headers(project['installation_owner'], 300)
    environment_state = generate_environment_state(project, mods_to_load)
    time_since_last_commit = int(time.time()) - environment_state['last_commit_time']

    if environment_state['last_commit_time'] > project['last_commit_time']:
        log.info(f"Last repo commit time is later than improvement channel post ({environment_state['last_commit_time']} > {int(project['last_commit_time'])}), updating project")
        project['last_commit_time'] = environment_state['last_commit_time']
        db.projects.set(project_id, project)

    if environment_state == prev_environment_state and not force:
        log.info(f"Abandoning sync test for project \"{project['name']}\" due to environment state matching previous run")
        consider_disabling_after_inactivity(project, time.time(), True)
        return

    if time_since_last_commit < 60 and not force:
        log.info(f"Abandoning sync test for project \"{project['name']}\" due to time since last commit being too short ({time_since_last_commit} seconds)")
        consider_disabling_after_inactivity(project, time.time(), True)
        return

    log.info(f"Starting sync check for project: {project['name']} ({project_id})")
    db.misc.set('last_game_sync_start_time', int(start_time))
    log.info(f"Environment state changes: {DeepDiff(prev_environment_state, environment_state, ignore_order=True, ignore_numeric_type_changes=True, verbose_level=2)}")
    remove_save_files()

    if do_mod_updates:
        update_mods(mods_to_load)
    else:
        log.warning("Skipping mod updates")

    get_mod_everest_yaml.cache_clear()
    generate_blacklist(mods_to_load)
    log.info(f"Created blacklist, launching game with {len(mods_to_load)} mod{plural(mods_to_load)}")
    sentry_sdk.metrics.distribution('sync-mods_loaded', len(mods_to_load), attributes=sentry_attributes)
    close_game()
    start_game(project['validate_room_labels'])

    # make sure path cache is correct while the game is launching
    main.generate_path_cache(project_id)
    path_cache = db.path_caches.get(project_id)

    if not path_cache and not force:
        log.info(f"Abandoning sync test due to path cache now being empty")
        consider_disabling_after_inactivity(project, time.time(), True)
        close_game()
        return

    # clone repo
    clone_time, repo_path = clone_repo(repo, project_id)
    asserts_added = {}
    sid_cache_files_removed = []
    og_tas_lines = {}

    # add asserts for cached SIDs
    try:
        sid_cache = db.sid_caches.get(project_id)
        log.info(f'Loaded {len(sid_cache)} cached SIDs')
    except db.DBKeyError:
        sid_cache = {}
        log.info("Created SID cache entry")

    # for checking specific files only
    if force_file:
        if not force_file.endswith('.tas'):
            force_file = f'{force_file}.tas'

        log.info(f"Only checking file {force_file}")
        path_cache = {force_file: path_cache[force_file]}

    for tas_filename in path_cache:
        file_path_repo = path_cache[tas_filename]

        if file_path_repo in sid_cache:
            sid = sid_cache[file_path_repo]

            if not sid_is_valid(sid):
                sid_cache_files_removed.append(file_path_repo)
                continue

            with open(str(repo_path / file_path_repo).replace('/', os.sep), 'r+') as tas_file:
                tas_lines = tas_file.readlines()
                og_tas_lines[tas_filename] = tas_lines.copy()

                for tas_line in enumerate(tas_lines):
                    if tas_line[1].lower() == '#start\n':
                        assert_line = f'Assert,Equal,{sid},{{Level.Session.Area.SID}}\n'
                        assert_line_num = tas_line[0] + 3
                        tas_lines.insert(assert_line_num, assert_line)
                        tas_file.seek(0)
                        tas_file.writelines(tas_lines)
                        asserts_added[file_path_repo] = (assert_line_num, assert_line)
                        break

    if asserts_added:
        log.info(f"Added SID assertions to {len(asserts_added)} file{plural(asserts_added)}: {asserts_added}")

    if sid_cache_files_removed:
        for removed_file in sid_cache_files_removed:
            del sid_cache[removed_file]

        db.sid_caches.set(project_id, sid_cache)
        log.warning(f"Removed {len(sid_cache_files_removed)} invalid cached SIDs: {sid_cache_files_removed}")

    host_sleep_scale = utils.host().sleep_scale

    if host_sleep_scale:
        log.info(f"Sleep scale will be {host_sleep_scale}")
        sleep_scale = host_sleep_scale
    else:
        sleep_scale_default = 0.75
        log.warning(f"Sleep scale defaulting to {sleep_scale_default}")
        sleep_scale = sleep_scale_default

    log.info(f"Previous desyncs: {previous_desyncs}")
    game_process = wait_for_game_load(mods_to_load, project['name'])

    for tas_filename in path_cache:
        file_path_repo = path_cache[tas_filename]
        file_path = repo_path / file_path_repo.replace('/', os.sep)

        if 'lobby' in file_path_repo.lower() and 'lobby' not in tas_filename.lower():
            log.info(f"Skipping {tas_filename} (lobby)")
            continue
        elif tas_filename in ('translocation.tas', 'mt_celeste_jazz_club.tas'):
            continue

        with open(file_path, 'rb') as tas_file:
            tas_file_raw = tas_file.read()

        # set up tas file
        tas_lines = tas_file_raw.replace(b'\r\n', b'\n').decode('UTF8').splitlines(keepends=True)
        tas_parsed = validation.parse_tas_file(tas_lines, False, False)

        if tas_filename not in og_tas_lines:
            og_tas_lines[tas_filename] = tas_lines.copy()

        if tas_parsed.found_finaltime:
            finaltime_line_lower = tas_lines[tas_parsed.finaltime_line_num].lower()
            has_filetime = finaltime_line_lower.startswith('filetime')
            finaltime_is_midway = finaltime_line_lower.startswith('midway')
            finaltime_line_blank = f'{tas_lines[tas_parsed.finaltime_line_num].partition(' ')[0]} \n'
            tas_lines[tas_parsed.finaltime_line_num] = finaltime_line_blank

            if has_filetime or finaltime_is_midway:
                clear_debug_save()

            if has_filetime:
                has_console_load = [line for line in tas_lines if line.startswith('console load')] != []

                if not has_console_load:
                    # if it starts from begin, then menu there. doesn't change mod
                    tas_lines[:0] = ['unsafe\n', 'console overworld\n', '2\n', '1,J\n', '94\n', '1,J\n', '56\n','1,U\n', '1,J\n', '14\n']
        else:
            log.info(f"{tas_filename} has no final time")
            continue

        if 'CollabUtils2' in mods_to_load:
            tas_lines.insert(0, f'Set,CollabUtils2.DisplayEndScreenForAllMaps,{not has_filetime}\n')

        tas_lines.insert(0, 'Set,Everest.ShowModOptionsInGame,False\n')
        tas_lines.append('\n***')

        with open(file_path, 'w', encoding='UTF8') as tas_file:
            tas_file.truncate()
            tas_file.write(''.join(tas_lines))

        # now run it
        time.sleep(0.5)
        initial_mtime = os.path.getmtime(file_path)
        file_sync_start_time = time.time()
        log.info(f"Sync checking {tas_filename} ({tas_parsed.finaltime_trimmed})")
        tas_started = False
        tas_finished = False
        sid = None
        game_crashed = False

        while not tas_started and not game_crashed:
            try:
                niquests.post(f'http://localhost:32270/tas/playtas?filePath={file_path}'.replace('+', '%2B'), timeout=10)
            except niquests.RequestException:
                if not game_process.is_running():
                    game_crashed = True
            else:
                crash_logs = os.listdir(crash_logs_dir)
                tas_started = True

        while not tas_finished and not game_crashed:
            if time.time() - file_sync_start_time > 3600 * 5:
                raise TimeoutError(f"File {tas_filename} in project {project['name']} has frozen after five hours")

            try:
                scaled_sleep(20 if has_filetime else 5)
                session_data = niquests.get('http://localhost:32270/tas/info?forceAllowCodeExecution=true', timeout=2).text
            except niquests.RequestException:
                if not game_process.is_running():
                    game_crashed = True
            else:
                tas_running = 'Running: True' in session_data
                session_current_frames = session_data.partition('CurrentFrame: ')[2].partition('<')[0]
                session_total_frames = session_data.partition('TotalFrames: ')[2].partition('<')[0]
                tas_finished = not tas_running or session_current_frames == session_total_frames

                if tas_finished:
                    try:
                        niquests.post('http://localhost:32270/tas/sendhotkey?id=Pause', timeout=2)  # resume if paused tas
                    except niquests.RequestException:
                        if not game_process.is_running():
                            game_crashed = True

                if not has_filetime:
                    sid = session_data.partition('SID: ')[2].partition(' (')[0]

        log.info("TAS has finished")
        files_timed += 1
        scaled_sleep(15 if has_filetime or 'SID:  ()' in session_data else 5)
        extra_sleeps = 0

        while not game_crashed and os.path.getmtime(file_path) == initial_mtime and extra_sleeps < 5:
            time.sleep(3 + (extra_sleeps ** 2))
            extra_sleeps += 1
            log.info(f"Extra sleeps: {extra_sleeps}")

        updated_crash_logs = os.listdir(crash_logs_dir)
        new_crash_logs = [file for file in updated_crash_logs if file not in crash_logs]

        if game_crashed or new_crash_logs:
            log.warning(f"Game crashed ({new_crash_logs}), restarting and continuing")
            scaled_sleep(10)
            close_game()
            scaled_sleep(5)
            start_game(project['validate_room_labels'])

            if new_crash_logs:
                desyncs.append((tas_filename, "Crashed game"))

                for new_crash_log_name in new_crash_logs[:10]:
                    with open(crash_logs_dir / new_crash_log_name, 'rb') as new_crash_log:
                        crash_logs_data[f'{new_crash_log_name}.gz'] = b64encode(gzip.compress(new_crash_log.read()))

            game_process = wait_for_game_load(mods_to_load, project['name'])
            continue

        # determine if it synced or not
        with open(file_path, 'rb') as tas_file:
            tas_updated = validation.as_lines(tas_file.read())

        tas_parsed_new = validation.parse_tas_file(tas_updated, False, False, tas_parsed.finaltime_type)

        # for silvers
        if has_filetime:
            clear_debug_save()

        if not tas_parsed_new.found_finaltime:
            log.warning(f"Desynced (no {finaltime_line_blank.partition(':')[0]})")
            log.info(session_data.partition('<pre>')[2].partition('</pre>')[0])
            desyncs.append((tas_filename, None))
            continue

        frame_diff = validation.calculate_time_difference(tas_parsed_new.finaltime, tas_parsed.finaltime)
        time_synced = frame_diff == 0
        time_delta = (f"{tas_parsed.finaltime_trimmed}({tas_parsed.finaltime_frames}) -> {tas_parsed_new.finaltime_trimmed}({tas_parsed_new.finaltime_frames}) "
                      f"({'+' if frame_diff > 0 else ''}{frame_diff}f)")

        if has_filetime or project['commit_any_time_saved']:
            log.info(f"Time: {tas_parsed_new.finaltime_trimmed}")

            if has_filetime:
                filetimes[tas_filename] = tas_parsed_new.finaltime_trimmed

            if not time_synced:
                if project['commit_any_time_saved'] and frame_diff > 0:  # god this logic is a mess
                    log.warning(f"Desynced: {time_delta}")
                    desyncs.append((tas_filename, time_delta))
                else:
                    new_time_line = tas_updated[tas_parsed_new.finaltime_line_num]
                    tas_lines_og = og_tas_lines[tas_filename]
                    tas_lines_og[validation.parse_tas_file(tas_lines_og, False, False).finaltime_line_num] = f'{new_time_line}\n'
                    commit_message = f"{'+' if frame_diff > 0 else ''}{frame_diff}f {tas_filename} ({tas_parsed_new.finaltime_trimmed})"
                    queued_update_commits.append((file_path, tas_lines_og, tas_file_raw, commit_message))
                    # don't commit now, since there may be desyncs
                    log.info("Queued for update commit")
        else:
            if tas_parsed_new.finaltime_frames is None:
                log_error(f"Couldn't parse final time frames for {file_path_repo}")
                continue

            log_command = log.info if time_synced else log.warning
            log_command(f"{'Synced' if time_synced else 'Desynced'}: {time_delta}")

            if time_synced:
                if file_path_repo not in sid_cache and sid_is_valid(sid):
                    sid_cache[file_path_repo] = sid
                    db.sid_caches.set(project_id, sid_cache)
                    log.info(f"Cached SID for {file_path_repo}: {sid}")
                elif not sid:
                    log.warning(f"Running {file_path_repo} yielded no SID")
            else:
                desyncs.append((tas_filename, time_delta))

    close_game()
    project = db.projects.get(project_id)  # update this, in case it has changed since starting
    project['sync_environment_state'] = environment_state
    project['filetimes'] = filetimes
    project['last_run_validation'] = int(clone_time)
    project['desyncs'] = [desync[0] for desync in desyncs]
    project['last_sync_check_elapsed_time'] = int(time.time() - start_time)
    new_desyncs = [d for d in desyncs if d[0] not in previous_desyncs]
    log.info(f"All desyncs: {desyncs}")
    log.info(f"New desyncs: {new_desyncs}")
    sentry_sdk.metrics.distribution('sync-all_desyncs', len(desyncs), attributes=sentry_attributes)
    sentry_sdk.metrics.distribution('sync-new_desyncs', len(new_desyncs), attributes=sentry_attributes)
    sentry_sdk.metrics.distribution('sync-files_tested', files_timed, attributes=sentry_attributes)
    report_text = report_log = None

    if new_desyncs:
        new_desyncs_formatted = format_desyncs(new_desyncs)
        desyncs_formatted = format_desyncs(desyncs)
        desyncs_block = '' if desyncs == new_desyncs else f"\nAll desyncs:\n```\n{desyncs_formatted}```"
        report_text = f"Sync check found {len(new_desyncs)} new desync{plural(new_desyncs)} ({files_timed} file{plural(files_timed)} tested):" \
                      f"\n```\n{new_desyncs_formatted}```{desyncs_block}"[:1900]
        stream_handler.flush()
        report_log = b64encode(gzip.compress(re_redact_token.sub("'token': [REDACTED]", current_log.getvalue()).encode('UTF8')))

    disabled_text = consider_disabling_after_inactivity(project, clone_time, False)
    db.projects.set(project_id, project)
    crash_logs_data_report = crash_logs_data if report_text else {}
    db.send_sync_result(db.SyncResultType.NORMAL, {'project_id': project_id, 'report_text': report_text, 'disabled_text': disabled_text,
                                                   'log': report_log, 'crash_logs': crash_logs_data_report})
    log.info("Wrote sync result to DB")
    update_commit_files_changed = 0
    update_commit_single_commit_message = None

    # commit updated fullgame files
    if queued_update_commits:
        log.info(f"Potentially committing updated fullgame files: \"{[i[0] for i in queued_update_commits]}\"")
        clone_repo(repo, project_id, gen_token.access_token(project['installation_owner'], 300))

    for queued_commit in queued_update_commits:
        file_path, lines, raw_file, commit_message = queued_commit
        lines_joined = ''.join(lines)
        desyncs_found = [d for d in desyncs if d[0][:-4] in lines_joined]

        # but only if all the files in them sync
        if desyncs_found:
            log.info(f"Not committing updated fullgame file {file_path} due to desyncs: {desyncs_found}")
            continue

        log.info(f"Preparing to commit updated fullgame file: \"{commit_message}\"")
        lines_encoded = main.convert_line_endings(lines_joined.encode('UTF8'), raw_file)
        update_commit_files_changed += 1
        update_commit_single_commit_message = commit_message

        with open(file_path, 'wb') as tas_file:
            tas_file.truncate()
            tas_file.write(lines_encoded)

    if update_commit_files_changed and not safe_mode:
        if update_commit_files_changed == 1:
            commit_message = update_commit_single_commit_message
        else:
            commit_messages = [queued_commit[3] for queued_commit in queued_update_commits]
            commit_message = f"Updated {update_commit_files_changed} fullgame files\n\n{'\n'.join(commit_messages)}"

        log.info("Committing updated fullgame file(s)")
        time.sleep(0.2)
        base_dir = os.getcwd()
        os.chdir(repo_path)
        subprocess.run(['git', 'add', '.'])
        subprocess.run(['git',
                        '-c', 'user.name=celestetas-improvements-tracker[bot]',
                        '-c', 'user.email=104732884+celestetas-improvements-tracker[bot]@users.noreply.github.com',
                        'commit',
                        '-m', commit_message])
        subprocess.run(['git', 'push'])
        commit_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], encoding='UTF8').strip()
        os.chdir(base_dir)
        commit_url = f'https://github.com/{repo}/commit/{commit_sha}'
        log.info(f"Successfully committed: {commit_url}")

        if project_id == 598945702554501130:
            db.send_sync_result(db.SyncResultType.MAINGAME_COMMIT, {'maingame_message': f"Committed `{commit_message}` <{commit_url}>"})

    elapsed_time = time.time() - start_time
    log.info(f"Sync check time: {format_elapsed_time(elapsed_time)}")
    sentry_sdk.metrics.distribution('sync-project_check_time', elapsed_time, attributes=sentry_attributes)


def clone_repo(repo: str, project_id: int, access_token: str | None = None):
    repo_cloned = repo.partition('/')[2]
    repo_cloned_rename = f'{repo_cloned} {project_id}'
    repos_path = game_dir() / 'repos'
    repo_path = repos_path / repo_cloned_rename
    repos_path.mkdir(exist_ok=True)

    if repo_path.is_dir():
        shutil.rmtree(repo_path, onexc=del_rw)

    time.sleep(0.1)
    cwd = os.getcwd()
    os.chdir(repos_path)
    clone_time = time.time()

    if access_token:
        clone_url = f'https://x-access-token:{access_token}@github.com/{repo}'
    else:
        clone_url = f'https://github.com/{repo}'

    subprocess.run(['git', 'clone', '--depth=1', '--recursive', clone_url], capture_output=True)
    os.rename(repo_cloned, repo_cloned_rename)
    os.chdir(cwd)
    log.info(f"Cloned repo to {repo_path}")
    return clone_time, repo_path


def clear_debug_save():
    try:
        niquests.post('http://localhost:32270/console?command=overworld', timeout=10)
        scaled_sleep(4)
        niquests.post('http://localhost:32270/console?command=clrsav', timeout=10)
        scaled_sleep(4)
        log.info("Cleared debug save")
        scaled_sleep(4)
    except (niquests.Timeout, niquests.ConnectionError):
        pass


def format_desyncs(desyncs: list) -> str:
    formatted = []

    for desync in desyncs:
        if desync[1]:
            formatted.append(f'{desync[0]}: {desync[1]}')
        else:
            formatted.append(desync[0])

    return '\n'.join(formatted)


def generate_blacklist(mods_to_load: set):
    installed_mods = [item.name for item in (game_dir() / 'Mods').glob('*') if item.name.endswith('.zip')]
    blacklist = []

    for installed_mod in installed_mods:
        if installed_mod.removesuffix('.zip') not in mods_to_load:
            blacklist.append(installed_mod)

    with open(game_dir() / 'Mods/blacklist.txt', 'w') as blacklist_txt:
        blacklist_txt.write("# This file has been created by the Improvements Tracker\n")
        blacklist_txt.write('\n'.join(blacklist))


# for when headless is enabled
def update_mods(mods: set):
    gb_mods = get_gb_mods()
    updated_mod_count = 0

    for mod in mods:
        mod_spaces = mod.replace('_', ' ')

        if mod_spaces in gb_mods:
            mod_gb = gb_mods[mod_spaces]
        else:
            mod_gb = gb_mods[mod]

        installed_version = get_mod_everest_yaml(mod)['Version']
        latest_version = mod_gb['Version']

        if installed_version != latest_version:
            log.info(f"Updating \"{mod}\" from {installed_version} to {latest_version}")
            start_time = time.time()
            r_mmdl = niquests.get(mod_gb['URL'], timeout=600)
            utils.handle_potential_request_error(r_mmdl, 200)
            mods_dir().joinpath(f'{mod}.zip').write_bytes(r_mmdl.content)
            log.info(f"Done in {time.time() - start_time:.1f} seconds, wrote {len(r_mmdl.content)} bytes")
            updated_mod_count += 1

    sentry_sdk.metrics.distribution('sync-updated_mods', updated_mod_count, attributes=sentry_attributes)


# remove all files related to any save
def remove_save_files():
    saves_dir = game_dir() / 'Saves'
    save_files = [saves_dir / file for file in os.listdir(saves_dir) if file.startswith('debug') or (file[0].isdigit() and file[0] != '0')]

    if platform.system() == 'Linux':
        saves_dir = Path('~/.local/share/Celeste/Saves').expanduser()
        backups_dir = Path('~/.local/share/Celeste/Backups').expanduser()
        save_files += [saves_dir / file for file in os.listdir(saves_dir) if re_save_file.match(file)]
        save_files += [backups_dir / file for file in os.listdir(backups_dir) if re_save_file.match(file)]

    for save_file in save_files:
        os.remove(save_file)

    try:
        log.info(f"Removed {len(save_files)} save files")
    except AttributeError:
        pass


def post_cleanup():
    generate_blacklist(set())
    remove_save_files()


def del_rw(function, path, excinfo):
    os.chmod(path, stat.S_IWRITE)
    os.remove(path)


def start_game(validate_room_labels: bool = False):
    if platform.system() == 'Linux':
        subprocess.Popen(['gnome-terminal', '--', f'{game_dir()}/run_celeste.sh', '--validate-room-labels' if validate_room_labels else ''])
    else:
        subprocess.Popen(f'{game_dir()}\\Celeste.exe{' --validate-room-labels' if validate_room_labels else ''}', creationflags=0x00000010)  # the creationflag is for not waiting until the process exits

    if validate_room_labels:
        log.info("Validating room labels enabled")


def wait_for_game_load(mods: set, project_name: str):
    import psutil
    game_loaded = False
    last_game_loading_notify = time.perf_counter()
    start_time = time.time()

    while not game_loaded:
        try:
            scaled_sleep(5)
            niquests.get('http://localhost:32270/', timeout=2)
        except niquests.RequestException:
            current_time = time.perf_counter()

            if current_time - last_game_loading_notify > 60:
                last_game_loading_notify = current_time

            if time.time() - start_time > 3600:
                raise TimeoutError(f"Game failed to load after an hour for project {project_name}")
        else:
            game_loaded = True

    sentry_sdk.metrics.distribution('sync-game_load_time', time.time() - start_time, attributes=sentry_attributes)
    mod_versions_start_time = time.perf_counter()
    scaled_sleep(5)
    log.info(f"Game loaded, mod versions: {mod_versions(mods)}")
    scaled_sleep(max(0, 10 - (time.perf_counter() - mod_versions_start_time)))
    process_name = 'Celeste' if platform.system() == 'Linux' else 'Celeste.exe'

    for process in psutil.process_iter(['name']):
        if process.name() == process_name:
            if platform.system() == 'Windows':
                process.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
                log.info("Set game process to low priority")

            return process


def close_game():
    if platform.system() == 'Linux':
        close_game_linux()
    else:
        close_game_windows()


def close_game_linux():
    import psutil
    closed = False

    for process in psutil.process_iter(('name',)):
        process_name = process.name()

        if process_name == 'Celeste':
            process.kill()
            log.info("Closed Celeste")
            closed = True
        elif 'studio' in process_name and 'celeste' in process_name:
            process.kill()
            log.info("Closed Studio")

    if not closed:
        log.info("No running game to close")


def close_game_windows():
    import psutil
    closed = False

    try:
        # https://docs.microsoft.com/en-us/windows-server/administration/windows-commands/tasklist
        processes = str(subprocess.check_output('tasklist /fi "STATUS eq running"')).split(r'\r\n')
    except subprocess.CalledProcessError:
        processes = []
        log_error()

    for process_line in processes:
        if '.exe' not in process_line:
            continue

        process_name = process_line.split('.exe')[0]
        process_pid = int(process_line.split('.exe')[1].split()[0])

        if process_name == 'Celeste':
            try:
                psutil.Process(process_pid).kill()
                log.info("Closed Celeste")
                closed = True
            except psutil.NoSuchProcess:
                log_error()
        elif 'studio' in process_name.lower() and 'celeste' in process_name.lower():
            try:
                psutil.Process(process_pid).kill()
                log.info("Closed Studio")
            except psutil.NoSuchProcess:
                log_error()

    if not closed:
        log.info("No running game to close")


@functools.cache
def get_mod_dependencies(mod: str) -> set:
    everest_yaml = get_mod_everest_yaml(mod)
    dependencies = set()

    if everest_yaml and 'Dependencies' in everest_yaml:
        for dependency in everest_yaml['Dependencies']:
            if dependency['Name'] in ('Everest', 'EverestCore', 'Celeste'):
                continue

            dependencies.add(dependency['Name'])
            dependencies |= get_mod_dependencies(dependency['Name'])

    return dependencies


@functools.cache
def get_mod_everest_yaml(mod: str, zip_path: Optional[Path] = None) -> Optional[dict]:
    if not zip_path:
        zip_path = mods_dir().joinpath(f'{mod}.zip')

    if not zip_path.is_file():
        log.warning(f"Path {zip_path} is missing for mod {mod}")
        return None

    with zipfile.ZipFile(zip_path) as mod_zip:
        yaml_name = None

        if zipfile.Path(mod_zip, 'everest.yaml').is_file():
            yaml_name = 'everest.yaml'
        elif zipfile.Path(mod_zip, 'everest.yml').is_file():
            yaml_name = 'everest.yml'

        if yaml_name:
            with mod_zip.open(yaml_name) as everest_yaml:
                from ruamel.yaml import YAML
                yaml_loaded = YAML(typ='safe').load(everest_yaml)[0]

                if not 'Version' in yaml_loaded:
                    log.warning(f"\"Version\" is missing from YAML in mod {mod} at {zip_path}")

                return yaml_loaded
        else:
            log.warning(f"everest.yaml is missing from mod {mod} at {zip_path}")
            return None


def mod_versions(mods: set) -> str:
    versions = []

    for mod in mods:
        everest_yaml = get_mod_everest_yaml(mod)
        versions.append(f"{mod} = {everest_yaml['Version'] if everest_yaml else "UNKNOWN"}")

    return ", ".join(sorted(versions))


def generate_environment_state(project: dict, mods: set) -> dict:
    log.info("Generating environment state")
    state = {'host': utils.cached_hostname(), 'last_commit_time': 0, 'everest_version': everest_installed_version(),
             'mod_versions': {}, 'game_sync_hash': game_sync_hash, 'sid_caches_exist': True}

    for project_key in ('excluded_items', 'installation_owner', 'is_lobby', 'repo', 'subdir', 'validate_room_labels', 'commit_any_time_saved'):
        state[project_key] = project[project_key]

    try:
        r_commits = niquests.get(f'https://api.github.com/repos/{project['repo']}/commits', headers=main.headers, params={'per_page': 1}, timeout=10)
        utils.handle_potential_request_error(r_commits, 200)
    except niquests.RequestException:
        log_error()
        return project['sync_environment_state']

    if r_commits.status_code == 200:
        commit = orjson.loads(r_commits.content)
        state['last_commit_time'] = int(dateutil.parser.parse(commit[0]['commit']['author']['date']).timestamp())

    gb_mods = get_gb_mods()

    if gb_mods:
        for mod in mods:
            if mod in gb_mods:
                mod_gb = gb_mods[mod]
            else:
                mod_spaces = mod.replace('_', ' ')

                if mod_spaces in gb_mods:
                    mod_gb = gb_mods[mod_spaces]
                else:
                    mod_gb = gb_mods[mod]

            state['mod_versions'][mod] = mod_gb['Version']
    else:
        log.error("No GB mods, reusing previous from environment state")
        state['mod_versions'] = project['sync_environment_state']['mod_versions']

    try:
        db.sid_caches.get(project['project_id'], consistent_read=False)
    except db.DBKeyError:
        state['sid_caches_exist'] = False

    log.info(f"Done: {state}")
    assert len(state['mod_versions']) == len(mods)
    return state


def consider_disabling_after_inactivity(project: dict, reference_time: Union[int, float], from_abandoned: bool) -> Optional[str]:
    time_since_last_commit = int(reference_time) - int(project['last_commit_time'])
    disabled_text = ("Disabled sync checking after a month of no improvements. If you would like to reenable it, use the `/edit_project` command. "
                     "Otherwise, it will be automatically reenabled on the next valid improvement/draft.")

    if time_since_last_commit > 2629800 and project['do_run_validation'] and project['project_id'] != 598945702554501130:
        project['do_run_validation'] = False
        project['sync_check_timed_out'] = True
        log.warning(f"Disabled auto sync check after {time_since_last_commit} seconds of inactivity")

        if from_abandoned:
            db.projects.set(project['project_id'], project)
            db.send_sync_result(db.SyncResultType.AUTO_DISABLE, {'project_id': int(project['project_id']), 'disabled_text': disabled_text})
        else:
            # don't need to return projects since it's mutable
            return disabled_text


def format_elapsed_time(elapsed_time: float) -> str:
    hours, seconds = divmod(elapsed_time, 3600)
    minutes = seconds / 60
    return f"{int(hours)}h {int(minutes)}m"


def get_gb_mods() -> Optional[dict]:
    global gb_mods_cache
    current_time = int(time.time())

    if gb_mods_cache and current_time - gb_mods_cache[0] < 60:
        return gb_mods_cache[1]

    try:
        r_mods = niquests.get('https://maddie480.ovh/celeste/everest_update.yaml', timeout=60)
        utils.handle_potential_request_error(r_mods, 200)
    except niquests.RequestException:
        log_error()

        if gb_mods_cache:
            log.warning(f"Using outdated ({current_time - gb_mods_cache[0]} seconds old) GB mods from cache")
            return gb_mods_cache[1]

        return None

    from ruamel.yaml import YAML
    gb_mods = YAML(typ='safe').load(r_mods.content)
    gb_mods_cache = (current_time, gb_mods)
    return gb_mods


@functools.cache
def mods_dir() -> Path:
    mods_path = Path('Mods')  # expects a symlink
    mods_path_resolved = mods_path.resolve()

    if not mods_path.is_dir() or not mods_path_resolved.is_dir() or not (mods_path_resolved / 'CelesteTAS.zip').is_file():
        raise FileNotFoundError("ok where'd my mods go")
    else:
        return mods_path_resolved


@functools.cache
def game_dir() -> Path:
    game_path = Path('celeste')  # expects a symlink
    game_path_resolved = game_path.resolve()
    celeste_filename = 'Celeste' if platform.system() == 'Linux' else 'Celeste.exe'

    if not game_path.is_dir() or not game_path_resolved.is_dir() or not (game_path_resolved / celeste_filename).is_file():
        raise FileNotFoundError("ok where'd the game go")
    else:
        return game_path_resolved


def everest_update_to_stable():
    installed_everest = everest_installed_version()
    latest_everest = everest_latest_stable_version()

    if latest_everest and installed_everest != latest_everest:
        log.info(f"Updating Everest from {installed_everest} to {latest_everest}")
        current_dir = os.getcwd()
        os.chdir(game_dir())
        everest_download_and_extract_stable()

        if platform.system() == 'Linux':
            subprocess.run(['chmod', '+x', 'MiniInstaller-linux'], capture_output=True)
            install_log = subprocess.run(['./MiniInstaller-linux', 'headless'], capture_output=True)
        else:
            install_log = subprocess.run('MiniInstaller-win64.exe headless', capture_output=True)

        log.info(f"Installed:\n{install_log.stdout.decode('UTF8')}")
        Path('installed_everest_version.txt').write_text(str(latest_everest))
        os.chdir(current_dir)
        everest_installed_version.cache_clear()
        db.send_sync_result(db.SyncResultType.REPORTED_ERROR, {'time': int(time.time()), 'error':  # ik it's the reported error type but it's like fine
            f"Updated Everest from {installed_everest} to {latest_everest} on {utils.cached_hostname()}"})
    else:
        log.info(f"Everest version: {installed_everest}")


@functools.cache
def everest_latest_stable_version() -> Optional[int]:
    try:
        azure_params = {'statusFilter': 'completed', 'resultFilter': 'succeeded', 'branchName': 'refs/heads/stable', 'definitions': 3}
        r_everest = niquests.get('https://dev.azure.com/EverestAPI/Everest/_apis/build/builds', headers={'Content-Type': 'application/json'}, params=azure_params, timeout=10)
        utils.handle_potential_request_error(r_everest, 200)
    except niquests.RequestException:
        log_error()
        return None

    everest_builds = orjson.loads(r_everest.content)
    return everest_builds['value'][0]['id'] + 700


# don't actually parse the install cause that would be hard
@functools.cache
def everest_installed_version() -> int:
    try:
        installed_everest_version_path = game_dir() / 'installed_everest_version.txt'
    except FileNotFoundError:
        return 0

    if installed_everest_version_path.is_file():
        return int(installed_everest_version_path.read_text())
    else:
        if latest_everest := everest_latest_stable_version():
            installed_everest_version_path.write_text(str(latest_everest))
            return latest_everest
        else:
            return 0


def everest_download_and_extract_stable():
    r_everest_release = niquests.get('https://api.github.com/repos/EverestAPI/Everest/releases/latest',
                                     headers={'Accept': 'application/vnd.github.v3+json', 'X-GitHub-Api-Version': '2022-11-28'})
    utils.handle_potential_request_error(r_everest_release, 200)
    everest_release = orjson.loads(r_everest_release.content)

    for asset in everest_release['assets']:
        if (browser_download_url := asset['browser_download_url']).endswith('/main.zip'):
            log.info(f"Downloading from {browser_download_url}")
            r_zip = niquests.get(browser_download_url)
            utils.handle_potential_request_error(r_zip, 200)
            log.info(f"Downloaded {len(r_zip.content)} bytes")

            with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zip_file:
                zip_file.extractall()
                shutil.copytree('main', os.getcwd(), dirs_exist_ok=True)
                return

    log.error("Failed to download latest stable Everest")


def scaled_sleep(seconds: float):
    time.sleep(seconds * sleep_scale)


def log_error(message: Optional[str] = None):
    error = utils.log_error(message)
    db.send_sync_result(db.SyncResultType.REPORTED_ERROR, {'time': int(time.time()), 'error': error[-1950:]})


def b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode('UTF8')


def sid_is_valid(sid: str) -> bool:
    return sid not in ('', 'null') and 'Cannot access instance field' not in sid and 'Not found' not in sid


log: Union[logging.Logger, utils.LogPlaceholder] = utils.LogPlaceholder()
re_redact_token = re.compile(r"'token': '[^']*'")
re_save_file = re.compile(r"([1-9]|\d{2,})(?:-modsavedata|-mod(?:save|session)-[\w\s]+)?\.celeste")
game_sync_hash = None
sleep_scale = 1.0
gb_mods_cache: dict | None = None
sentry_attributes = {}

if __name__ == '__main__':
    run_syncs()
