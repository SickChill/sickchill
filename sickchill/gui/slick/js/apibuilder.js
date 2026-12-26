$(document).ready(() => {
    // Perform an API call
    $('[data-action="api-call"]').on('click', function () {
        const parameters = $('[data-command="' + $(this).data('command-name') + '"]');
        const profile = $('#option-profile').is(':checked');
        const targetId = $(this).data('target');
        const timeId = $(this).data('time');
        let url = scRoot + $('#' + $(this).data('base-url')).text();
        const urlId = $(this).data('url');

        $.each(parameters, (index, item) => {
            const name = $(item).attr('name');
            let value = $(item).val();

            if (!(name !== undefined && value !== undefined && name !== value && value)) {
                return;
            }

            if ($.isArray(value)) {
                value = value.join('|');
            }

            url += '&' + name + '=' + value;
        });

        if (profile) {
            url += '&profile=1';
        }

        const requestTime = Date.now();
        $.get(url, (data, textStatus, jqXHR) => {
            const responseTime = Date.now() - requestTime;
            const jsonp = $('#option-jsonp').is(':checked');
            const responseType = jqXHR.getResponseHeader('content-type') || '';
            const target = $(targetId);

            $(timeId).text(responseTime + 'ms');
            $(urlId).text(url + (jsonp ? '&jsonp=foo' : ''));

            if (responseType.slice(0, 6) === 'image/') {
                target.html($('<img/>', {src: url}));
            } else {
                const json = JSON.stringify(data, null, 4);

                if (jsonp) {
                    target.text('foo(' + json + ');');
                } else {
                    target.text(json);
                }
            }

            target.parents('.result-wrapper').removeClass('hidden');
        });
    });

    // Remove the result of an API call
    $('[data-action="clear-result"]').on('click', function () {
        $($(this).data('target')).html('').parents('.result-wrapper').addClass('hidden');
    });

    function loadShowEpisodes(show, callback) {
        if (!show) {
            callback({});
            return;
        }

        if (Object.hasOwn(episodes, show)) { // eslint-disable-line no-undef
            callback(episodes[show]); // eslint-disable-line no-undef
            return;
        }

        $.getJSON(scRoot + '/apibuilder_episodes/', {showid: show})
            .done(data => {
                episodes[show] = data || {}; // eslint-disable-line no-undef
                callback(episodes[show]); // eslint-disable-line no-undef
            })
            .fail(() => {
                callback({});
            });
    }

    function clearSelectOptions(select) {
        if (!select || select.length === 0) {
            return;
        }

        select.find('option:gt(0)').remove();
        select.prop('selectedIndex', 0);
    }

    function fillEpisodeOptions(select, showEpisodes, season) {
        select.removeClass('hidden');
        select.find('option:gt(0)').remove();

        const seasonEpisodes = (showEpisodes && showEpisodes[season]) || [];
        for (const episode of seasonEpisodes) {
            select.append($('<option>', {
                value: episode,
                label: 'Episode ' + episode,
            }));
        }
    }

    function fillSeasonOptions(select, showEpisodes) {
        select.removeClass('hidden');
        select.find('option:gt(0)').remove();

        for (const season of Object.keys(showEpisodes || {})) {
            select.append($('<option>', {
                value: season,
                label: (season === '0') ? 'Specials' : 'Season ' + season,
            }));
        }
    }

    // Update the list of episodes
    $('[data-action="update-episodes"]').on('change', function () {
        const command = $(this).data('command');
        const select = $('[data-command="' + command + '"][name="episode"]');

        if (select === undefined) {
            return;
        }

        const season = $(this).val();
        const show = $('[data-command="' + command + '"][name="indexerid"]').val();
        clearSelectOptions(select);

        loadShowEpisodes(show, showEpisodes => {
            const currentShow = $('[data-command="' + command + '"][name="indexerid"]').val();
            const currentSeason = $('[data-command="' + command + '"][name="season"]').val();
            if (currentShow !== show || currentSeason !== season) {
                return;
            }

            fillEpisodeOptions(select, showEpisodes, season);
        });
    });

    // Update the list of seasons
    $('[data-action="update-seasons"]').on('change', function () {
        const command = $(this).data('command');
        const select = $('[data-command="' + command + '"][name="season"]');

        if (select === undefined) {
            return;
        }

        const show = $(this).val();
        const episodeSelect = $('[data-command="' + command + '"][name="episode"]');
        clearSelectOptions(select);
        clearSelectOptions(episodeSelect);

        loadShowEpisodes(show, showEpisodes => {
            const currentShow = $('[data-command="' + command + '"][name="indexerid"]').val();
            if (currentShow !== show) {
                return;
            }

            fillSeasonOptions(select, showEpisodes);
        });
    });

    // Enable command search
    $.fn.goTo = function () {
        $('html, body').animate({
            scrollTop: $(this).offset().top - $('nav').outerHeight(true) + 'px',
        }, 'fast');
        return this;
    };

    $('#command-search').typeahead({
        source: commands, // eslint-disable-line no-undef
    });
    $('#command-search').on('change', function () {
        const command = $(this).typeahead('getActive');
        if (!command) {
            return;
        }

        const commandObject = $('[href="#command-' + command.replace('.', '-') + '"]');
        commandObject.click();

        setTimeout(() => {
            commandObject.goTo();
        }, 250);
    });
});
