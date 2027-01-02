window.SICKCHILL ||= {};
window.SICKCHILL.home = {
    init() {
        // Reset the layout for the activated tab (when using ui tabs)
        $('#showTabs').tabs({
            activate() {
                $('.show-grid').isotope('layout');
            },
        });
    },
    index() {
        // Resets the tables sorting, needed as we only use a single call for both tables in tablesorter
        $('.resetsorting').on('click', () => {
            $('table').trigger('filterReset');
        });

        // Handle filtering in the poster layout
        $('#filterShowName').on('input', __.debounce(() => {
            $('.show-grid').isotope({
                filter() {
                    const name = $(this).find('.show-title').html().trim().toLowerCase();
                    return name.includes($('#filterShowName').val().toLowerCase());
                },
            });
        }, 500));

        function resizePosters(newSize) {
            let fontSize = 0;
            let logoWidth = 0;
            let borderRadius = 0;
            let borderWidth = 0;

            if (newSize < 125) { // Small
                borderRadius = 3;
                borderWidth = 4;
            } else if (newSize < 175) { // Medium
                fontSize = 9;
                logoWidth = 40;
                borderRadius = 4;
                borderWidth = 5;
            } else { // Large
                fontSize = 11;
                logoWidth = 50;
                borderRadius = 6;
                borderWidth = 6;
            }

            // If there's a poster popup, remove it before resizing
            $('#posterPopup').remove();

            if (fontSize === undefined) {
                $('.show-details').hide();
            } else {
                $('.show-details').show();
                $('.show-dlstats, .show-quality, .show-network-name').css('fontSize', fontSize);
                $('.show-network-image').css('width', logoWidth);
            }

            $('.show-container').css({
                width: newSize,
                borderWidth,
                borderRadius,
            });
        }

        function safeGetItem(key) {
            try {
                return localStorage.getItem(key);
            } catch {
                return null;
            }
        }

        function safeSetItem(key, value) {
            try {
                localStorage.setItem(key, value);
            } catch {}
        }

        let posterPopupDisabled = safeGetItem('posterPopupDisabled') === 'true';
        let posterHoverTimer = null;

        let posterSize = Number.parseInt(safeGetItem('posterSize'), 10);

        if (typeof (posterSize) !== 'number' || Number.isNaN(posterSize)) {
            posterSize = 188;
        }

        resizePosters(posterSize);

        $('#posterSizeSlider').slider({
            min: 75,
            max: 250,
            value: posterSize,
            change(event, ui) {
                safeSetItem('posterSize', ui.value);
                resizePosters(ui.value);
                $('.show-grid').isotope('layout');
            },
        });

        $('#posterPopupToggle').prop('checked', !posterPopupDisabled).on('change', function () {
            posterPopupDisabled = !$(this).is(':checked');
            safeSetItem('posterPopupDisabled', posterPopupDisabled ? 'true' : 'false');
            if (!posterPopupDisabled) {
                return;
            }

            clearTimeout(posterHoverTimer);
            posterHoverTimer = null;
            $('#posterPopup').remove();
        });

        $('#rootDirSelect').on('change', () => {
            $('#rootDirForm').submit();
        });

        $('img#network').on('error', function () {
            $(this).parent().text($(this).attr('alt'));
            $(this).remove();
        });

        function wrappingMinWidth($table, maxChars, floorCh) {
            const textCh = Math.max(floorCh, Math.ceil(maxChars / 2));
            const $scroll = $table.closest('.horizontal-scroll');
            const viewportPx = ($scroll.length > 0 ? $scroll.innerWidth() : window.innerWidth) || window.innerWidth || 0;
            const capPx = Math.max(1, Math.floor(viewportPx * 0.4));
            return `min(${textCh}ch, max(${floorCh}ch, ${capPx}px))`;
        }

        function setWrappingColumnMins($table) {
            let $header = $table.find('thead th.home-col-show');
            let $all = $table.find('.home-col-show');
            if ($header.length === 0 || !$header.is(':visible')) {
                $all.css('min-width', '');
            } else {
                let maxChars = 0;
                $table.find('tbody td.home-col-show').each(function () {
                    maxChars = Math.max(maxChars, $(this).text().trim().length);
                });
                $all.css('min-width', wrappingMinWidth($table, maxChars, 12));
            }

            $header = $table.find('thead th.home-col-location');
            $all = $table.find('.home-col-location');
            if ($header.length === 0 || !$header.is(':visible')) {
                $all.css('min-width', '');
            } else {
                let maxChars = 0;
                $table.find('tbody td.home-col-location').each(function () {
                    maxChars = Math.max(maxChars, $(this).text().trim().length);
                });
                $all.css('min-width', wrappingMinWidth($table, maxChars, 12));
            }

            $header = $table.find('thead th.home-col-network');
            $all = $table.find('.home-col-network');
            if ($header.length === 0 || !$header.is(':visible')) {
                $all.css('min-width', '');
            } else {
                let maxChars = 0;
                $table.find('tbody td.home-col-network').each(function () {
                    const label = ($(this).find('span').attr('title') || $(this).text()).trim();
                    maxChars = Math.max(maxChars, label.length);
                });
                $all.css('min-width', wrappingMinWidth($table, maxChars, 8));
            }
        }

        $('#showListTableShows:has(tbody tr), #showListTableAnime:has(tbody tr)').each(function () {
            $(this).tablesorter({
                sortList: [[7, 1], [2, 0]],
                textExtraction: {
                    0(node) {
                        return $(node).find('time').attr('datetime');
                    },
                    1(node) {
                        return $(node).find('time').attr('datetime');
                    },
                    2(node) {
                        return latinize($(node).text().normalize('NFC'));
                    },
                    3(node) {
                        return ($(node).find('span').prop('title') || 'zunknown').toLowerCase();
                    },
                    4(node) {
                        return $(node).find('span').text().toLowerCase();
                    },
                    5(node) {
                        const progress = $(node).find('div').attr('data-progress-percentage');
                        const progressResult = progress === undefined ? -Infinity : (progress.length > 0 && Number.parseFloat(progress)) || 0;
                        const total = $(node).find('div').attr('data-progress-total');
                        const totalTesult = total === undefined ? -Infinity : (total.length > 0 && Number.parseInt(total, 10)) || 0;
                        return (progressResult * 100 * 1000) + totalTesult;
                    },
                    6(node) {
                        return $(node).data('show-size');
                    },
                    7(node) {
                        return ($(node).find('span').attr('title') || 'No').toLowerCase();
                    },
                    9(node) {
                        return latinize($(node).text().normalize('NFC'));
                    },
                },
                widgets: ['saveSort', 'zebra', 'stickyHeaders', 'filter', 'columnSelector'],
                headers: {
                    0: {sorter: 'realISODate'},
                    1: {sorter: 'realISODate'},
                    2: {sorter: 'loadingNames'},
                    4: {sorter: 'quality'},
                    5: {sorter: 'digit'},
                    6: {sorter: 'digit'},
                    7: {filter: 'parsed'},
                    9: {sorter: 'text'},
                },
                widgetOptions: {
                    filter_columnFilters: true, // eslint-disable-line camelcase
                    filter_hideFilters: true, // eslint-disable-line camelcase
                    stickyHeaders_offset: 50, // eslint-disable-line camelcase
                    stickyHeaders_xScroll: $(this).closest('.horizontal-scroll'), // eslint-disable-line camelcase
                    filter_saveFilters: false, // eslint-disable-line camelcase
                    filter_functions: { // eslint-disable-line camelcase
                    // HOWTO: https://mottie.github.io/tablesorter/docs/example-widget-filter-custom.html#notes
                        5(exact, normalized, filterInput) {
                            let isTest = false;
                            const pct = Math.floor((normalized % 1) * 1000);
                            const doCompare = {
                                '<'(a, b) {
                                    return a < b;
                                },
                                '<='(a, b) {
                                    return a <= b;
                                },
                                '>='(a, b) {
                                    return a >= b;
                                },
                                '>'(a, b) {
                                    return a > b;
                                },
                            };

                            if (filterInput === '') {
                                isTest = true;
                            } else {
                                let result = filterInput.match(/(<|<=|>=|>)\s?(\d+)/);
                                if (result) {
                                // Compare using the matched operator
                                    const comp = doCompare[result[1]];
                                    if (comp(pct, Number.parseInt(result[2], 10))) {
                                        isTest = true;
                                    }
                                }

                                result = filterInput.match(/(\d+)\s(-|to)\s+(\d+)/i);
                                if (result && ((result[2] === '-') || (result[2] === 'to')) && (pct >= Number.parseInt(result[1], 10)) && (pct <= Number.parseInt(result[3], 10))) {
                                    isTest = true;
                                }

                                result = filterInput.match(/(=)?\s?(\d+)\s?(=)?/);
                                if (result && ((result[1] === '=') || (result[3] === '=')) && Number.parseInt(result[2], 10) === pct) {
                                    isTest = true;
                                }

                                if (!Number.isNaN(Number.parseFloat(filterInput)) && Number.isFinite(filterInput) && Number.parseInt(filterInput, 10) === pct) {
                                    isTest = true;
                                }
                            }

                            return isTest;
                        },
                    },
                    columnSelector_mediaquery: false, // eslint-disable-line camelcase
                    columnSelector_saveColumns: true, // eslint-disable-line camelcase
                    columnSelector_columns: { // eslint-disable-line camelcase
                        9: false,
                    },
                },
                sortStable: true,
                sortAppend: [[2, 0]],
            });
            setWrappingColumnMins($(this));
            $(this).on('columnUpdate', () => {
                setWrappingColumnMins($(this));
            });
        });

        $(window).on('resize.homeListCols', __.debounce(() => {
            $('#showListTableShows, #showListTableAnime').each(function () {
                setWrappingColumnMins($(this));
            });
        }, 200));

        function posterSortCriteria(sortValue) {
            switch (sortValue) {
                case 'progress': {
                    return ['progress', 'total', 'name'];
                }

                case 'date': {
                    return ['date', 'status', 'name'];
                }

                case 'status': {
                    return ['status', 'progress', 'name'];
                }

                case 'network': {
                    return ['network', 'name'];
                }

                default: {
                    return 'name';
                }
            }
        }

        const posterSortData = {
            name(itemElement) {
                const name = $(itemElement).attr('data-name') || '';
                const regex = new RegExp('^((?:' + getMeta('settings.GRAMMAR_ARTICLES') + String.raw`)\s)`, 'i');
                return latinize((metaToBool('settings.SORT_ARTICLE') ? name : name.replace(regex, '')).toLowerCase().normalize('NFC'));
            },
            network(itemElement) {
                const network = $(itemElement).attr('data-network') || '';
                return latinize(network.toLowerCase().normalize('NFC'));
            },
            date(itemElement) {
                const date = $(itemElement).attr('data-date') || '';
                return (date.length > 0 && Number.parseInt(date, 10)) || Infinity;
            },
            progress(itemElement) {
                const progress = $(itemElement).attr('data-progress') || '';
                return (progress.length > 0 && Number.parseFloat(progress)) || 0;
            },
            total(itemElement) {
                const totalEps = $(itemElement).attr('data-progress-total') || '';
                return (totalEps.length > 0 && Number.parseInt(totalEps, 10)) || 0;
            },
            status: '[data-status]',
        };

        const posterMasonry = {
            layoutMode: 'masonry',
            masonry: {
                isFitWidth: true,
                horizontalOrder: true,
            },
        };

        $('.loading-spinner').hide();
        $('.show-grid').show().isotope({
            itemSelector: '.show-container',
            sortBy: posterSortCriteria(getMeta('settings.POSTER_SORTBY')),
            sortAscending: getMeta('settings.POSTER_SORTDIR'),
            ...posterMasonry,
            getSortData: posterSortData,
        });
        bindMasonryImageLayout($('.show-grid'));

        // When posters are small enough to not display the .show-details
        // table, display a larger poster when hovering.
        $('.show-container').on('mouseenter', function () {
            if (posterPopupDisabled) {
                return;
            }

            const poster = $(this);
            const details = poster.find('.show-network-image');
            if (details[0].style.cssText !== 'width: 0px;') {
                return;
            }

            posterHoverTimer = setTimeout(() => {
                posterHoverTimer = null;
                if (posterPopupDisabled) {
                    return;
                }

                $('#posterPopup').remove();

                const popup = poster.clone().attr({
                    id: 'posterPopup',
                });
                const origLeft = poster.offset().left;
                const origWidth = poster.width();
                const origHeight = poster.height();
                const origTop = poster.offset().top;
                popup.css({
                    position: 'absolute',
                    margin: 0,
                    top: origTop,
                    left: origLeft,
                    zIndex: 9999,
                });

                popup.find('.show-details').show();
                popup.on('mouseleave', function () {
                    $(this).animate({
                        height: origHeight + 8,
                        width: origWidth + 8,
                        top: origTop,
                        left: origLeft,
                    });
                });
                popup.appendTo('body');

                const height = 438;
                const width = 250;
                let newTop = (origTop + (poster.height() / 2)) - (height / 2);
                let newLeft = (origLeft + (poster.width() / 2)) - (width / 2);

                // Make sure the popup isn't outside the viewport
                const margin = 5;
                const scrollTop = $(window).scrollTop();
                const scrollLeft = $(window).scrollLeft();
                const scrollBottom = scrollTop + $(window).innerHeight();
                const scrollRight = scrollLeft + $(window).innerWidth();
                if (newTop < scrollTop + margin) {
                    newTop = scrollTop + margin;
                }

                if (newLeft < scrollLeft + margin) {
                    newLeft = scrollLeft + margin;
                }

                if (newTop + height + margin > scrollBottom) {
                    newTop = scrollBottom - height - margin;
                }

                if (newLeft + width + margin > scrollRight) {
                    newLeft = scrollRight - width - margin;
                }

                popup.animate({
                    top: newTop,
                    left: newLeft,
                    width: 250,
                    height: 438,
                });
            }, 300);
        }).on('mouseleave', () => {
            if (posterHoverTimer !== null) {
                clearTimeout(posterHoverTimer);
            }
        });

        $('#layout').on('change', function () {
            window.location.assign($(this).find('option:selected').val());
        });

        $('#postersort').on('change', function () {
            $('.show-grid').isotope({
                ...posterMasonry,
                sortBy: posterSortCriteria($(this).val()),
            });
            $.post($(this).find('option:selected').data('sort'));
        });

        $('#postersortdirection').on('change', function () {
            $('.show-grid').isotope({
                ...posterMasonry,
                sortAscending: ($(this).val() === 'true'),
            });
            $.post($(this).find('option:selected').data('sort'));
        });

        $('#popover').popover({
            placement: 'bottom',
            html: true, // Required if content has HTML
            content: '<div id="popover-target"></div>',
        }).on('shown.bs.popover', () => { // Bootstrap popover event triggered when the popover opens
            // call this function to copy the column selection code into the popover
            $.tablesorter.columnSelector.attachTo($('#showListTableShows'), '#popover-target');
            if (metaToBool('settings.ANIME_SPLIT_HOME')) {
                $.tablesorter.columnSelector.attachTo($('#showListTableAnime'), '#popover-target');
            }
        });
    },
    displayShow() {
        if (metaToBool('settings.FANART_BACKGROUND')) {
            const backgroundPath = getMeta('showBackgroundImage') || scRoot + '/cache/images/' + $('#showID').attr('value') + '.fanart.jpg';
            $.backstretch(backgroundPath);
            $('.backstretch').css('opacity', getMeta('settings.FANART_BACKGROUND_OPACITY')).fadeIn('500');
        }

        $('.displayShowTable').tablesorter(episodeTableSorterOptions());

        $('.displayShowTable').ajaxEpSearch({colorRow: true});

        function enableLink(link) {
            // A direct handler that returns false stops the event before the list listener.
            link.off('click.disabled');
            link.prop('enableClick', '1');
            link.fadeTo('fast', 1);
        }

        function disableLink(link) {
            link.off('click.disabled');
            link.prop('enableClick', '0');
            link.fadeTo('fast', 0.5);
        }

        $('#episode-list').on('click', '.play-on-kodi', function () {
            if ($(this).prop('enableClick') === '0') {
                return false;
            }

            const selectedEpisode = $(this);
            const playModal = $('#playOnKodiModal');

            $('#playOnKodiModal .btn.btn-success').off('click.playOnKodi').on('click.playOnKodi', () => {
                disableLink(selectedEpisode);
                playModal.modal('hide');

                const kodiIcon = selectedEpisode.children('.displayshow-play-icon-kodi');
                kodiIcon.hide();
                selectedEpisode.children('.kodi-play-spinner').remove();
                const spinner = $('<span/>').addClass('loading-spinner16 kodi-play-spinner').attr({title: 'Playing'});
                selectedEpisode.append(spinner);

                const restoreKodiIcon = title => {
                    spinner.remove();
                    kodiIcon.prop('title', title);
                    selectedEpisode.attr('title', title);
                    kodiIcon.show();
                    enableLink(selectedEpisode);
                };

                const host = $('#kodi-play-host').val();
                $.getJSON(selectedEpisode.prop('href') + '&host=' + host)
                    .done(data => {
                        const failed = !data || !data.result || data.result.toLowerCase() === 'failure';
                        restoreKodiIcon(failed ? 'Failed' : 'Success');
                    })
                    .fail(() => {
                        restoreKodiIcon('Failed');
                    });
                return false;
            });
            playModal.modal('show');
            return false;
        });

        $('#episode-list').on('click', '.epSubtitlesSearch', function () {
            if ($(this).prop('enableClick') === '0') {
                return false;
            }

            const link = $(this);
            disableLink(link);

            const icon = link.children('span');
            icon.prop('class', 'loading-spinner16');
            icon.prop('title', 'Queuing');

            $.getJSON(link.attr('href'), data => {
                if (data.result.toLowerCase() === 'failure') {
                    icon.prop('class', 'displayshow-icon-disable');
                    icon.prop('title', data.errorMessage || data.result || 'Failed');
                    enableLink(link);
                    return;
                }

                // Search is queued; notification fires when the worker finishes
                let title = data.message || _('Subtitle search queued');
                if (data.queued && data.blocked_by) {
                    title = _('Queued') + ' (' + data.blocked_by + ' ' + _('search running') + ')';
                    icon.prop('class', 'displayshow-icon-clock');
                } else {
                    icon.prop('class', 'loading-spinner16');
                }

                icon.prop('title', title);
                // Keep link disabled until page reload / notification; avoid duplicate queue items
            });
            return false;
        });

        $('#episode-list').on('click', '.epRetrySubtitlesSearch', function () {
            if ($(this).prop('enableClick') === '0') {
                return false;
            }

            const selectedEpisode = $(this);
            const subtitleModal = $('#confirmSubtitleDownloadModal');

            $('#confirmSubtitleDownloadModal .btn.btn-success').off('click.subtitleQueue').on('click.subtitleQueue', () => {
                disableLink(selectedEpisode);
                subtitleModal.modal('hide');

                const img = selectedEpisode.children('img');
                img.hide();

                selectedEpisode.append($('<span/>').attr({class: 'loading-spinner16', title: 'Queuing'}));
                const icon = selectedEpisode.children('span');

                $.getJSON(selectedEpisode.prop('href'), data => {
                    if (data.result.toLowerCase() === 'failure') {
                        icon.prop('class', 'displayshow-icon-disable');
                        icon.prop('title', data.errorMessage || 'Failed');
                        enableLink(selectedEpisode);
                        return;
                    }

                    let title = data.message || _('Subtitle search queued');
                    if (data.queued && data.blocked_by) {
                        title = _('Queued') + ' (' + data.blocked_by + ' ' + _('search running') + ')';
                        icon.prop('class', 'displayshow-icon-clock');
                    }

                    icon.prop('title', title);
                });
                return false;
            });
            subtitleModal.modal('show');
            return false;
        });

        $('#seasonJump').on('change', () => {
            const $seasonJumpOpt = $('#seasonJump option:selected');
            const id = $seasonJumpOpt.val();
            if (id && id !== 'jump') {
                const season = $seasonJumpOpt.data('season');
                scrollToSeasonElement(id.slice(1), 'collapseSeason-' + season, id);
            }

            $('#seasonJump').val('jump');
        });

        $('#seasonJumpLinks a').on('click', event_ => {
            const seasonId = String($(event_.currentTarget).data('season') || '');
            if (!seasonId) {
                return false;
            }

            // Link data-season is "season-N". The tbody id is collapseSeason-N.
            const seasonNumber = seasonId.startsWith('season-') ? seasonId.slice('season-'.length) : seasonId;
            scrollToSeasonElement(seasonId, 'collapseSeason-' + seasonNumber, seasonId);
            return false;
        });

        $('#prevShow').on('click', () => {
            $('#pickShow option:selected').prev('option').prop('selected', 'selected');
            $('#pickShow').change();
        });

        $('#nextShow').on('click', () => {
            $('#pickShow option:selected').next('option').prop('selected', 'selected');
            $('#pickShow').change();
        });

        $('#changeStatus').on('click', () => {
            const epArray = [];

            $('.epCheck').each(function () {
                if (this.checked === true) {
                    epArray.push($(this).attr('id'));
                }
            });

            if (epArray.length === 0) {
                return false;
            }

            const parameters = {
                show: $('#showID').attr('value'),
                eps: epArray,
                status: $('#statusSelect').val(),
            };
            $.post(scRoot + '/home/setStatus', parameters, () => {
                location.reload(true);
            });
        });

        $('#episode-list').on('click', '.seasonCheck', function () {
            const seasCheck = this.checked;
            const seasNo = $(this).attr('id');
            $('#collapseSeason-' + seasNo).collapse('show');
            $('.epCheck:visible[id^="' + seasNo + 'x"]').each(function () {
                this.checked = seasCheck;
            });
        });

        let lastCheck = null;
        $('#episode-list').on('click', '.epCheck', function (event) {
            if (!lastCheck || !event.shiftKey) {
                lastCheck = this; // eslint-disable-line unicorn/no-this-assignment
                return;
            }

            const check = this; // eslint-disable-line unicorn/no-this-assignment
            let found = 0;

            $('.epCheck').each(function () {
                if (found === 2) {
                    return false;
                }

                if (found === 1) {
                    this.checked = lastCheck.checked;
                }

                if (this === check || this === lastCheck) {
                    found++;
                }
            });
        });

        // Selects all visible episode checkboxes.
        $('.seriesCheck').on('click', () => {
            $('.epCheck:visible').each(function () {
                this.checked = true;
            });
            $('.seasonCheck:visible').each(function () {
                this.checked = true;
            });
        });

        // Clears all visible episode checkboxes and the season selectors
        $('.clearAll').on('click', () => {
            $('.epCheck:visible').each(function () {
                this.checked = false;
            });
            $('.seasonCheck:visible').each(function () {
                this.checked = false;
            });
        });

        // Handle the show selection dropbox
        $('#pickShow').on('change', function () {
            const value = $(this).val();
            if (value === 0) {
                return;
            }

            window.location.assign(scRoot + '/home/displayShow?show=' + value);
        });

        // Show/hide different types of rows when the checkboxes are changed
        $('#checkboxControls input').on('change', function () {
            const whichClass = $(this).attr('id');
            $(this).showHideRows(whichClass);
        });

        // Initially show/hide all the rows according to the checkboxes
        $('#checkboxControls input').each(function () {
            const status = this.checked;
            $('tr.' + $(this).attr('id')).each(function () {
                if (status) {
                    $(this).show();
                } else {
                    $(this).hide();
                }
            });
        });

        $.fn.showHideRows = function (whichClass) {
            const status = $('#checkboxControls > input, #' + whichClass).is(':checked');
            $('tr.' + whichClass).each(function () {
                if (status) {
                    $(this).show();
                } else {
                    $(this).hide();
                }
            });

            // Hide season headers with no episodes under them.
            // Collapse sets display on the tbody, not the row. :visible would treat that season as empty and hide its wrapper for good.
            $('div.seasonheader').each(function () {
                const seasonNo = $(this).attr('data-season-id');
                const numberRows = $('tr.season-' + seasonNo).filter(function () {
                    return this.style.display !== 'none';
                }).length;
                if (numberRows === 0) {
                    $(this).hide();
                    $('#' + seasonNo + '-cols').hide();
                } else {
                    $(this).show();
                    $('#' + seasonNo + '-cols').show();
                }
            });
        };

        function setEpisodeSceneNumbering(forSeason, forEpisode, sceneSeason, sceneEpisode) {
            const showId = $('#showID').val();
            const indexer = $('#indexer').val();

            $.getJSON(scRoot + '/home/setSceneNumbering', {
                show: showId,
                indexer,
                forSeason,
                forEpisode,
                sceneSeason: sceneSeason === '' ? null : sceneSeason,
                sceneEpisode: sceneEpisode === '' ? null : sceneEpisode,
            }, data => {
                // Set the values we get back
                if (data.sceneSeason === null || data.sceneEpisode === null) {
                    $('#sceneSeasonXEpisode_' + showId + '_' + forSeason + '_' + forEpisode).val('');
                } else {
                    $('#sceneSeasonXEpisode_' + showId + '_' + forSeason + '_' + forEpisode).val(data.sceneSeason + 'x' + data.sceneEpisode);
                }

                if (!data.success) {
                    if (data.errorMessage) {
                        notifyModal(data.errorMessage);
                    } else {
                        notifyModal('Update failed.');
                    }
                }
            });
        }

        function setAbsoluteSceneNumbering(forAbsolute, sceneAbsolute) {
            const showId = $('#showID').val();
            const indexer = $('#indexer').val();

            $.getJSON(scRoot + '/home/setSceneNumbering', {
                show: showId,
                indexer,
                forAbsolute,
                sceneAbsolute: sceneAbsolute === '' ? null : sceneAbsolute,
            }, data => {
                // Set the values we get back
                if (data.sceneAbsolute === null) {
                    $('#sceneAbsolute_' + showId + '_' + forAbsolute).val('');
                } else {
                    $('#sceneAbsolute_' + showId + '_' + forAbsolute).val(data.sceneAbsolute);
                }

                if (!data.success) {
                    if (data.errorMessage) {
                        notifyModal(data.errorMessage);
                    } else {
                        notifyModal('Update failed.');
                    }
                }
            });
        }

        function setInputValidInvalid(valid, element) {
            if (valid) {
                $(element).css({'background-color': '#90EE90', color: '#FFF', 'font-weight': 'bold'}); // Green
                return true;
            }

            $(element).css({'background-color': '#FF0000', color: '#FFF!important', 'font-weight': 'bold'}); // Red
            return false;
        }

        $('#episode-list').on('change', '.sceneSeasonXEpisode', function () {
            // Strip non-numeric characters
            $(this).val($(this).val().replaceAll(/[^\dx]*/gi, ''));
            const forSeason = $(this).attr('data-for-season');
            const forEpisode = $(this).attr('data-for-episode');
            const m = $(this).val().match(/^(\d+)x(\d+)$/i);
            const onlyEpisode = $(this).val().match(/^(\d+)$/);

            let sceneSeason = null;
            let sceneEpisode = null;
            let isValid;
            if (m) {
                sceneSeason = m[1];
                sceneEpisode = m[2];
                isValid = setInputValidInvalid(true, $(this));
            } else if (onlyEpisode) {
                // For example when '5' is filled in instead of '1x5', asume it's the first season
                sceneSeason = forSeason;
                sceneEpisode = onlyEpisode[1];
                isValid = setInputValidInvalid(true, $(this));
            } else {
                isValid = setInputValidInvalid(false, $(this));
            }

            // Only perform the request when there is a valid input
            if (isValid) {
                setEpisodeSceneNumbering(forSeason, forEpisode, sceneSeason, sceneEpisode);
            }
        });

        $('#episode-list').on('change', '.sceneAbsolute', function () {
            // Strip non-numeric characters
            $(this).val($(this).val().replaceAll(/[^\dx]*/gi, ''));
            const forAbsolute = $(this).attr('data-for-absolute');

            const m = $(this).val().match(/^(\d{1,3})$/);
            const sceneAbsolute = m ? m[1] : null;

            setAbsoluteSceneNumbering(forAbsolute, sceneAbsolute);
        });

        bindEpisodeTips(document);
        $.fn.generateStars = function () {
            return this.each((i, element) => {
                $(element).html($('<span/>').width($(element).text() * 12));
            });
        };

        $('.imdbstars').generateStars();

        $('#popover').popover({
            placement: 'bottom',
            html: true, // Required if content has HTML
            content: '<div id="popover-target"></div>',
        })
        // Bootstrap popover event triggered when the popover opens
            .on('shown.bs.popover', () => {
                $('.displayShowTable').each((index, item) => {
                    $.tablesorter.columnSelector.attachTo(item, '#popover-target');
                });
            });

        // Moved and rewritten this from displayShow. This changes the button when clicked for collapsing/expanding the
        // Season to Show Episodes or Hide Episodes.
        $('#episode-list').on('hide.bs.collapse', '.collapse.toggle', function () {
            const result = /collapseSeason-(\d+)/.exec(this.id);
            $('#showseason-' + result[1]).text(_('Show Episodes'));
        });
        $('#episode-list').on('show.bs.collapse', '.collapse.toggle', function () {
            const result = /collapseSeason-(\d+)/.exec(this.id);
            $('#showseason-' + result[1]).text(_('Hide Episodes'));
        });

        loadRemainingEpisodes();
    },
    editShow() {
        $('#location').fileBrowser({title: _('Select Show Location')});

        SICKCHILL.common.QualityChooser.init();

        $('#anime').on('change', () => {
            SICKCHILL.common.updateBlackWhiteList(getMeta('show.name'));
        });
        if (!SICKCHILL.common.isAnimeFormatSelected()) {
            $('#anime-extras, #anime-numbering').hide();
            $('#blackwhitelist').hide();
        }

        $('#submit').on('click', () => {
            const allExceptions = $('#exceptions_list').find('optgroup').get().map(group => {
                const season = $(group).data('season');
                const exceptions = $(group).find('option:enabled').get().map(option => {
                    const exception = $(option).val();

                    return encodeURIComponent(exception);
                }).join('|');

                return exceptions.length === 0 ? null : [season, exceptions].join(':');
            }).filter(Boolean);

            $('#exceptions').val(allExceptions);

            if (SICKCHILL.common.isAnimeFormatSelected()) {
                generateBlackWhiteList(); // eslint-disable-line no-undef
            }
        });

        $('#addSceneName').on('click', () => {
            const season = $('#SceneSeason').find(':selected').data('season');
            const sceneEx = $('#SceneName').val();

            const group = $('.exceptions_list optgroup[data-season="' + season + '"]').get()[0];
            const placeholder = $(group).find('option.empty');

            const exceptions = new Set($(group).find('option:not(.empty)').get().map(element => $(element).val()));

            // If we already have the exception or the field is empty return
            if (exceptions.has(sceneEx) || sceneEx.trim() === '') {
                $('#SceneName').val('');
                return;
            }

            const newException = $('<option data-season=' + season + '>').text(sceneEx).val(sceneEx);

            $(group).append(newException);
            placeholder.remove();

            $('#SceneName').val('');
        });

        $('#removeSceneName').on('click', () => {
            const option = $('#exceptions_list').find('option:selected');
            const group = option.closest('optgroup');

            if (group.find('option').length < 2) {
                const newOption = $('<option disabled class="empty">');
                newOption.text(_('None'));

                group.append(newOption);
            }

            option.remove();
        });

        $('.custom-image').imageSelector();
    },
    manual_search_show_releases() { // eslint-disable-line camelcase
        $('#manualSearchShowTable:has(tbody tr)').tablesorter({
            widgets: ['zebra', 'filter'],
            textExtraction: (function () {
                return {
                    0(node) { // Provider
                        return $(node).attr('title');
                    },
                };
            })(),
            headers: (function () {
                return {
                    3: {sorter: 'quality'},
                    4: {sorter: 'metric'},
                    7: {sorter: false, filter: false},
                };
            })(),
            widgetOptions: {
                filter_hideFilters: true, // eslint-disable-line camelcase
            },
        });
    },
    postProcess() {
        $('#episodeDir').fileBrowser({
            title: _('Select Unprocessed Episode Folder'),
            key: 'postprocessPath',
        });
    },
    status() {
        $('#schedulerStatusTable').tablesorter({
            widgets: ['saveSort', 'zebra'],
            textExtraction: {
                5(node) {
                    return $(node).data('seconds');
                },
                6(node) {
                    return $(node).data('seconds');
                },
            },
            headers: {
                5: {sorter: 'digit'},
                6: {sorter: 'digit'},
            },
        });
        $('#queueStatusTable').tablesorter({
            widgets: ['saveSort', 'zebra'],
            sortList: [[3, 0], [4, 0], [2, 1]],
        });
    },
    restart() {
        const originalPid = String(scPID);
        const restartTimeoutMs = 180_000;
        let sawServerDown = false;
        let pollTimer = null;
        let failTimer = null;
        let refreshTimer = null;
        let finished = false;

        const stopTimer = (timer, clear) => {
            if (timer !== null) {
                clear(timer);
            }

            return null;
        };

        const stopPolling = () => {
            pollTimer = stopTimer(pollTimer, clearInterval);
            failTimer = stopTimer(failTimer, clearTimeout);
            refreshTimer = stopTimer(refreshTimer, clearInterval);
        };

        const markShutDown = () => {
            $('#restart_message').show();
            $('#shut_down_loading').hide();
            $('#shut_down_success').show();
        };

        const showRestartFailed = () => {
            if (finished) {
                return;
            }

            finished = true;
            stopPolling();
            $('#restart_loading').hide();
            $('#restart_failure').show();
            $('#restart_fail_message').show();
        };

        const homePageUrl = () => scRoot + '/home/';

        const startRefreshPoll = () => {
            refreshTimer = setInterval(() => {
                $.post(scRoot + '/home/is-alive/', () => {
                    if (refreshTimer === null) {
                        return;
                    }

                    refreshTimer = stopTimer(refreshTimer, clearInterval);
                    setTimeout(() => {
                        window.location.replace(homePageUrl());
                    }, 3000);
                }, 'jsonp');
            }, 1000);
        };

        const markRestarted = () => {
            if (finished) {
                return;
            }

            finished = true;
            pollTimer = stopTimer(pollTimer, clearInterval);
            failTimer = stopTimer(failTimer, clearTimeout);
            markShutDown();
            $('#restart_loading').hide();
            $('#restart_success').show();
            $('#refresh_message').show();
            startRefreshPoll();
        };

        const handleAliveResponse = data => {
            if (finished) {
                return;
            }

            const message = data === undefined ? undefined : data.msg;
            if (message === undefined || message === 'nope') {
                sawServerDown = true;
                markShutDown();
                return;
            }

            const pid = String(message);
            if (pid !== originalPid || sawServerDown) {
                markRestarted();
            }
        };

        const pollIsAlive = () => {
            $.post(scRoot + '/home/is-alive/', handleAliveResponse, 'jsonp').fail(() => {
                if (finished) {
                    return;
                }

                sawServerDown = true;
                markShutDown();
            });
        };

        failTimer = setTimeout(showRestartFailed, restartTimeoutMs);
        setTimeout(() => {
            pollIsAlive();
            pollTimer = setInterval(pollIsAlive, 1000);
        }, 5000);
    },
};

function episodeTableSorterOptions() {
    return {
        widgets: ['saveSort', 'stickyHeaders', 'columnSelector'],
        widgetOptions: {
            columnSelector_saveColumns: true, // eslint-disable-line camelcase
            columnSelector_layout: '<label><input type="checkbox"/>{name}</label>', // eslint-disable-line camelcase
            columnSelector_mediaquery: false, // eslint-disable-line camelcase
            columnSelector_cssChecked: 'checked', // eslint-disable-line camelcase
            stickyHeaders_offset: 50, // eslint-disable-line camelcase
        },
    };
}

function bindEpisodeTips(root) {
    $(root).find('.addQTip').each(function () {
        if ($(this).data('qtip')) {
            return;
        }

        $(this).css({cursor: 'help', 'text-shadow': '0px 0px 0.5px #666'});
        $(this).qtip({
            show: {solo: true},
            position: {viewport: $(window), my: 'left center', adjust: {y: -10, x: 2}},
            style: {tip: {corner: true, method: 'polygon'}, classes: 'qtip-rounded qtip-shadow ui-tooltip-sb'},
        });
    });
    if (typeof window.bindPlotTooltips === 'function') {
        window.bindPlotTooltips(root);
    }
}

function scrollToSeasonElement(elementId, collapseId, hash) {
    const target = document.querySelector(`#${CSS.escape(elementId)}`);
    const status = document.querySelector('#episode-load-status');
    if (!target) {
        if (!status) {
            return false;
        }

        status.dataset.pendingElement = elementId;
        status.dataset.pendingCollapse = collapseId || '';
        status.dataset.pendingHash = hash || '';
        status.dispatchEvent(new CustomEvent('episode-load-resume'));
        return false;
    }

    $('html,body').animate({scrollTop: $(target).offset().top - 50}, 'slow');
    if (collapseId) {
        $('#' + collapseId).collapse('show');
    }

    if (hash) {
        location.hash = hash;
    }

    if (status) {
        delete status.dataset.pendingElement;
        delete status.dataset.pendingCollapse;
        delete status.dataset.pendingHash;
    }

    return true;
}

function revealPendingSeason() {
    const status = document.querySelector('#episode-load-status');
    if (!status || !status.dataset.pendingElement) {
        return;
    }

    scrollToSeasonElement(status.dataset.pendingElement, status.dataset.pendingCollapse, status.dataset.pendingHash);
}

function applyEpisodeFilters() {
    if (typeof $.fn.showHideRows !== 'function') {
        return;
    }

    $('#checkboxControls input').each(function () {
        $(this).showHideRows($(this).attr('id'));
    });
}

function initAppendedEpisodeTables(list, existing, continued) {
    if (continued && existing.length > 0) {
        const $last = $(existing.at(-1));
        if ($last.hasClass('tablesorter')) {
            $last.trigger('update');
        }
    }

    $(list).find('.displayShowTable').each(function () {
        if (existing.includes(this)) {
            return;
        }

        $(this).tablesorter(episodeTableSorterOptions());
    });
}

function selectContinuedEpisodes(rows) {
    if (rows.length === 0) {
        return;
    }

    const seasonClass = [...rows[0].classList].find(name => name.startsWith('season-'));
    if (!seasonClass) {
        return;
    }

    const seasonBox = document.querySelector(`#${CSS.escape(seasonClass.slice('season-'.length))}`);
    if (!seasonBox || !seasonBox.classList.contains('seasonCheck') || !seasonBox.checked) {
        return;
    }

    for (const row of rows) {
        // Filters set display on the row. A collapsed tbody does not.
        if (row.style.display === 'none') {
            continue;
        }

        for (const box of row.querySelectorAll('input.epCheck')) {
            box.checked = true;
        }
    }
}

function appendEpisodeBatch(html) {
    const holder = document.createElement('div');
    holder.innerHTML = html;
    const batch = holder.querySelector('.episode-batch');
    const list = document.querySelector('#episode-list');
    const status = document.querySelector('#episode-load-status');
    if (!batch || !list || !status) {
        return null;
    }

    const existing = [...list.querySelectorAll(':scope .displayShowTable')];
    const continueBody = batch.querySelector(':scope .episode-batch-continue tbody');
    let continued = false;
    let continuedRows = [];
    if (continueBody) {
        const bodies = list.querySelectorAll(':scope .displayShowTable tbody');
        const lastBody = [...bodies].at(-1);
        const rows = [...continueBody.querySelectorAll('tr')];
        if (lastBody && rows.length > 0) {
            for (const row of rows) {
                lastBody.append(row);
            }

            continued = true;
            continuedRows = rows;
        }
    }

    const seasons = batch.querySelector('.episode-batch-seasons');
    if (seasons) {
        while (seasons.firstChild) {
            status.parentNode.insertBefore(seasons.firstChild, status);
        }
    }

    initAppendedEpisodeTables(list, existing, continued);
    bindEpisodeTips(list);
    applyEpisodeFilters();
    selectContinuedEpisodes(continuedRows);
    revealPendingSeason();
    return batch;
}

function setEpisodeLoadProgress(status, loaded, total) {
    const count = status.querySelector('.loaded-count');
    if (count) {
        count.textContent = String(loaded);
    }

    const totalCount = status.querySelector('.total-count');
    if (totalCount) {
        totalCount.textContent = String(total);
    }

    const percent = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : 100;
    const bar = status.querySelector('.progress-bar');
    if (bar) {
        bar.style.width = percent + '%';
        bar.setAttribute('aria-valuenow', String(percent));
    }

    status.dataset.offset = String(loaded);
    status.dataset.total = String(total);
}

function lastRenderedEpisode() {
    const rows = document.querySelectorAll('#episode-list .displayShowTable tbody tr');
    const row = [...rows].at(-1);
    if (!row) {
        return null;
    }

    const match = /^S(\d+)E(\d+)$/.exec(row.id);
    return match ? {season: match[1], episode: match[2]} : null;
}

function finishEpisodeLoad(status, total) {
    status.classList.remove('alert-info', 'alert-warning');
    status.classList.add('alert-success');
    const text = status.querySelector('.status-text');
    if (text) {
        text.textContent = _('All') + ' ' + total + ' ' + _('episodes loaded');
    }

    const pause = status.querySelector('.episode-load-pause');
    if (pause) {
        pause.remove();
    }

    window.setTimeout(() => {
        status.style.transition = 'opacity 0.4s';
        status.style.opacity = '0';
        window.setTimeout(() => {
            status.hidden = true;
        }, 400);
    }, 4000);
}

function showEpisodeLoadError(status, fetchNext) {
    const indicator = status.querySelector('.loading-indicator');
    if (!indicator) {
        return;
    }

    indicator.textContent = '';
    indicator.append(document.createTextNode(' – ' + _('could not load more episodes') + ' '));
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'btn btn-xs btn-warning episode-load-retry';
    retry.textContent = _('Retry');
    indicator.append(retry);
    retry.addEventListener('click', () => {
        indicator.textContent = ' – ' + _('loading more…');
        fetchNext();
    });
}

function loadRemainingEpisodes() {
    const status = document.querySelector('#episode-load-status');
    if (!status) {
        return;
    }

    let offset = Number(status.dataset.offset) || 0;
    let total = Number(status.dataset.total) || 0;
    const limit = Number(status.dataset.limit) || 100;
    let hasMore = true;
    let paused = false;
    let stopped = false;
    let inFlight = false;
    let request = null;

    function fetchNext() {
        // Deletions can make the loaded count reach total while the cursor still has rows after it.
        if (stopped || paused || inFlight || !hasMore) {
            if (!stopped && !paused && !inFlight && !hasMore) {
                finishEpisodeLoad(status, total);
            }

            return;
        }

        inFlight = true;
        const data = {
            show: status.dataset.show,
            offset: String(offset),
            limit: String(limit),
        };
        const cursor = lastRenderedEpisode();
        if (cursor) {
            data.last_season = cursor.season; // eslint-disable-line camelcase
            data.last_episode = cursor.episode; // eslint-disable-line camelcase
        }

        if (status.dataset.fromEdit === '1') {
            data.from_edit = '1'; // eslint-disable-line camelcase
        }

        const indicator = status.querySelector('.loading-indicator');
        if (indicator) {
            indicator.textContent = ' – ' + _('loading more…');
        }

        request = $.ajax({
            url: scRoot + '/home/displayShowEpisodes',
            data,
            headers: {'X-Requested-With': 'XMLHttpRequest'},
        });
        request.done(html => {
            const batch = appendEpisodeBatch(html);
            if (!batch) {
                showEpisodeLoadError(status, retryLoad);
                return;
            }

            const reportedTotal = Number(batch.dataset.total);
            if (Number.isFinite(reportedTotal) && reportedTotal > 0) {
                total = reportedTotal;
            }

            // The same end signal at both checks: the server says this page is the last, or it is empty.
            hasMore = batch.dataset.hasMore !== '0' && Number(batch.dataset.count) !== 0;
            const next = Number(batch.dataset.nextOffset);
            if (hasMore && (!Number.isFinite(next) || next <= offset)) {
                showEpisodeLoadError(status, retryLoad);
                return;
            }

            if (Number.isFinite(next) && next > offset) {
                offset = next;
            }

            setEpisodeLoadProgress(status, Math.min(offset, total), total);
            if (!hasMore) {
                finishEpisodeLoad(status, total);
                return;
            }

            if (!paused && !stopped) {
                window.setTimeout(fetchNext, 75);
            }
        });
        request.fail((_xhr, textStatus) => {
            if (textStatus === 'abort' || stopped) {
                return;
            }

            showEpisodeLoadError(status, retryLoad);
        });
        request.always(() => {
            inFlight = false;
            request = null;
        });
    }

    const pause = status.querySelector('.episode-load-pause');

    function retryLoad() {
        paused = false;
        if (pause) {
            pause.textContent = _('Pause');
        }

        fetchNext();
    }

    if (pause) {
        pause.addEventListener('click', () => {
            paused = !paused;
            pause.textContent = paused ? _('Resume') : _('Pause');
            const indicator = status.querySelector('.loading-indicator');
            if (paused) {
                if (indicator) {
                    indicator.textContent = ' – ' + _('paused');
                }

                return;
            }

            if (indicator) {
                indicator.textContent = ' – ' + _('loading more…');
            }

            fetchNext();
        });
    }

    status.addEventListener('episode-load-resume', () => {
        if (!paused) {
            return;
        }

        paused = false;
        if (pause) {
            pause.textContent = _('Pause');
        }

        fetchNext();
    });

    window.addEventListener('pagehide', event => {
        // Back-forward cache keeps this document. A real navigation must not resume.
        if (!event.persisted) {
            stopped = true;
        }

        if (request) {
            request.abort();
        }
    });
    window.addEventListener('pageshow', event => {
        if (!event.persisted) {
            return;
        }

        stopped = false;
        if (!paused && hasMore) {
            fetchNext();
        }
    });

    fetchNext();
}
