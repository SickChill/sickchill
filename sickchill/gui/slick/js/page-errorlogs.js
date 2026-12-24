window.SICKCHILL ||= {};
window.SICKCHILL.errorlogs = {
    init() {},
    index() {},
    viewlogs() {
        const logHeader = /^(?:AA )?(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) /;
        let newestTimestamp = '';
        let shownQuery = '';
        let snapshotId = 0;

        function currentQuery() {
            return [
                $('select[name=min_level]').val(),
                $('select[name=log_filter]').val(),
                $('#log_search').val(),
                $('#max_lines').val(),
            ].join('\n');
        }

        function postData(since) {
            const data = {
                min_level: $('select[name=min_level]').val(), // eslint-disable-line camelcase
                log_filter: $('select[name=log_filter]').val(), // eslint-disable-line camelcase
                log_search: $('#log_search').val(), // eslint-disable-line camelcase
                max_lines: $('#max_lines').val(), // eslint-disable-line camelcase
                log_only: 1, // eslint-disable-line camelcase
            };
            if (since) {
                data.since = since;
            }

            return data;
        }

        function splitLogLines(text) {
            if (!text) {
                return [];
            }

            const lines = String(text).split('\n');
            if (lines.at(-1) === '') {
                lines.pop();
            }

            return lines;
        }

        function lineElement(line) {
            return $('<div class="log-line">').text(line);
        }

        function displayedLines() {
            return $('#log_data .log-line').map((_, element) => $(element).text()).get();
        }

        function timestampFromLines(lines) {
            for (const line of lines) {
                const match = logHeader.exec(line);
                if (match) {
                    return match[1];
                }
            }

            return '';
        }

        function linesOverlap(incoming, displayed, index) {
            const suffixLength = incoming.length - index;
            return suffixLength > 0 && suffixLength <= displayed.length && displayed.slice(0, suffixLength).every((line, offset) => incoming[index + offset] === line);
        }

        function unseenPrefix(incoming, displayed) {
            if (displayed.length === 0) {
                return incoming;
            }

            for (let index = 0; index < incoming.length; index += 1) {
                if (incoming[index] === displayed[0] && linesOverlap(incoming, displayed, index)) {
                    return incoming.slice(0, index);
                }
            }

            return null;
        }

        function trimToLimit() {
            const limit = Number.parseInt($('#max_lines').val(), 10) || 500;
            const lines = $('#log_data .log-line');
            if (lines.length > limit) {
                lines.slice(limit).remove();
            }
        }

        function replaceLog(text, query) {
            if (query !== currentQuery()) {
                return;
            }

            const lines = splitLogLines(text);
            const container = $('#log_data');
            container.empty();
            for (const line of lines) {
                container.append(lineElement(line));
            }

            newestTimestamp = timestampFromLines(lines);
            shownQuery = query;
            snapshotId += 1;
        }

        function prependLog(text) {
            const incoming = splitLogLines(text);
            const displayed = displayedLines();
            const fresh = unseenPrefix(incoming, displayed);
            if (fresh === null) {
                return false;
            }

            if (fresh.length === 0) {
                return true;
            }

            const container = $('#log_data');
            const atTop = container.scrollTop() === 0;
            const previousHeight = container.prop('scrollHeight');
            for (const line of fresh.toReversed()) {
                container.prepend(lineElement(line));
            }

            trimToLimit();
            newestTimestamp = timestampFromLines(displayedLines()) || newestTimestamp;
            if (!atTop) {
                container.scrollTop(container.scrollTop() + (container.prop('scrollHeight') - previousHeight));
            }

            return true;
        }

        function applyWrap() {
            $('#log_data').toggleClass('log-nowrap', $('#log_wrap').val() === 'nowrap');
        }

        function fitLogPane() {
            const log = document.querySelector('#log_data');
            const footer = document.querySelector('.footer');
            if (!log || !footer) {
                return;
            }

            const bottomGap = 0;
            const available = window.innerHeight - log.getBoundingClientRect().top - footer.getBoundingClientRect().height - bottomGap;
            const height = Math.max(160, Math.floor(available));
            log.style.height = `${height}px`;
            log.style.maxHeight = `${height}px`;
        }

        newestTimestamp = timestampFromLines(displayedLines());
        shownQuery = currentQuery();
        applyWrap();
        fitLogPane();
        $(window).on('resize', fitLogPane);
        $('#log_wrap').on('change', applyWrap);

        $('#min_level,#log_filter,#log_search,#max_lines').on('keyup change', __.debounce(() => {
            if ($('#log_search').val().length > 0) {
                $('#log_filter option[value="<NONE>"]').prop('selected', true);
                $('#min_level option[value=5]').prop('selected', true);
            }

            $('#min_level').prop('disabled', true);
            $('#log_filter').prop('disabled', true);
            $('#max_lines').prop('disabled', true);
            document.body.style.cursor = 'wait';
            const url = scRoot + '/errorlogs/viewlog/';
            const query = currentQuery();
            $.post(url, postData(), data => {
                history.pushState('data', '', url);
                replaceLog(data, query); // Plain-text log, never parsed as HTML
                $('#min_level').prop('disabled', false);
                $('#log_filter').prop('disabled', false);
                $('#max_lines').prop('disabled', false);
                document.body.style.cursor = 'default';
            });
        }, 500));

        function updateLogData() {
            if ($('#log_update_toggle').data('state') === 'active') {
                const url = scRoot + '/errorlogs/viewlog/';
                const query = currentQuery();
                const since = query === shownQuery ? newestTimestamp : '';
                const snapshot = snapshotId;
                $.post(url, postData(since))
                    .then(data => {
                        if (query !== currentQuery()) {
                            return;
                        }

                        if (!since) {
                            replaceLog(data, query); // Plain-text log, never parsed as HTML
                            return;
                        }

                        if (snapshot !== snapshotId || prependLog(data)) {
                            return;
                        }

                        return $.post(url, postData(), snapshotData => {
                            replaceLog(snapshotData, query); // Plain-text log, never parsed as HTML
                        });
                    })
                    .always(() => {
                        setTimeout(updateLogData, 500);
                    });
                return;
            }

            setTimeout(updateLogData, 500);
        }

        updateLogData();

        $('#log_update_toggle').on('click', function () {
            const wasActive = $(this).data('state') === 'active'; // State before clicking
            $(this).data('state', wasActive ? 'paused' : 'active');
            $(this).find('i').toggleClass('fa-pause fa-play');
            $(this).find('span').text(wasActive ? _('Resume') : _('Pause'));
            $(this).attr('title', wasActive ? _('Resume updating the log on this page.') : _('Pause updating the log on this page.'));
            return false;
        });
    },
};
