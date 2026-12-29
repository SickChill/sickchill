const searchStatusUrl = scRoot + '/home/getManualSearchStatus';
let isFailedDownload = false;
let isQualityDownload = false;
let selectedEpisode = '';

$.fn.manualSearches = [];

function enableLink(link) {
    // A direct handler that returns false stops the event before the document listener.
    link.off('click.disabled');
    link.prop('enableClick', '1');
    link.fadeTo('fast', 1);
}

function disableLink(link) {
    link.off('click.disabled');
    link.prop('enableClick', '0');
    link.fadeTo('fast', 0.5);
}

// Helper function for pill styling
function buildStatusPill(statusText, quality) {
    if (!statusText) {
        return statusText || '';
    }

    let displayText = statusText; // Default to original text

    // If it already has quality in parentheses, wrap status part
    const match = statusText.match(/^(.+?)\s*\((.+?)\)$/);
    if (match) {
        const statusPart = match[1].trim();
        const qualityPart = match[2].trim();
        displayText = `<span class="status pill-${getPillClass(statusPart)}">${statusPart}</span> <span class="quality ${quality}">${qualityPart}</span>`;
    } else {
        // Plain status (like "Downloaded", "Skipped", etc.)
        displayText = `<span class="status pill-${getPillClass(statusText)}">${statusText}</span>`;
    }

    return displayText;
}

// Helper function for pill class
function getPillClass(status) {
    const lower = status.toLowerCase().trim();
    if (lower.includes('downloaded') || lower === 'success') {
        return 'downloaded';
    }

    if (lower.includes('snatched')) {
        return 'snatched';
    }

    if (lower.includes('skipped') || lower.includes('ignored') || lower.includes('archived')) {
        return 'archived';
    }

    if (lower.includes('wanted')) {
        return 'wanted';
    }

    return lower.includes('failed') ? 'failed' : 'unknown';
}

function updateImages(data) {
    $.each(data.episodes, (name, ep) => {
        // Try to get the <a> Element
        const link = $('a[id=' + ep.show + 'x' + ep.season + 'x' + ep.episode + ']');
        if (link.length === 0) {
            return;
        }

        const loadingClass = 'loading-spinner16';
        const queuedClass = 'displayshow-icon-clock';
        const searchClass = 'displayshow-icon-search';
        const icon = link.children('span');
        const parent = link.parent();
        let htmlContent = '';

        if (ep.searchstatus.toLowerCase() === 'searching') {
            icon.prop('class', loadingClass);
            icon.prop('title', 'Searching');
            icon.prop('alt', 'Searching');

            disableLink(link);
            htmlContent = '<span class="status pill-wanted">Searching...</span>'; // Optional nice pill
        } else if (ep.searchstatus.toLowerCase() === 'queued') {
            icon.prop('class', queuedClass);
            const queuedTitle = ep.blocked_by
                ? 'Queued (' + ep.blocked_by + ' search running)'
                : 'Queued';

            icon.prop('title', queuedTitle);
            icon.prop('alt', queuedTitle);

            disableLink(link);
            htmlContent = '<span class="status pill-wanted">' + queuedTitle + '</span>';
        } else if (ep.searchstatus.toLowerCase() === 'finished') {
            icon.prop('class', searchClass);
            if (ep.quality !== 'N/A' && $('#manualSearchModalFailed').length > 0) {
                link.prop('class', 'epRetry');
            }

            icon.prop('title', 'Search');
            icon.prop('alt', 'Search');
            enableLink(link);

            // Update status and quality
            htmlContent = buildStatusPill(ep.status, ep.quality);
            const row = parent.closest('tr');
            if (row.length > 0) {
                const listingClass = String(row.prop('class') || '')
                    .split(/\s+/)
                    .find(className => className.startsWith('listing-'));
                const statusClass = ep.overview + ' season-' + ep.season + ' seasonstyle';
                row.prop('class', listingClass ? listingClass + ' ' + statusClass : statusClass);
            }
        }

        // Update the status column if it exists
        parent.siblings('.col-status').html(htmlContent);
        // And location
        parent.siblings('.location').html(ep.location);
        // And size
        parent.siblings('.size').html(ep.size);
        // And qtip location
        if (ep.location) {
            parent.siblings('.episode').html('<span title="' + ep.location + '" class="addQTip">' + ep.episode + '</span>');
        }
    });
}

let manualSearchPollTimer;
let manualSearchIdleStreak = 0;
let manualSearchPollingStopped = false;
const manualSearchIdleStopAfter = 3;

function episodeListFromStatus(data) {
    const episodes = (data && data.episodes) || [];
    return Array.isArray(episodes) ? episodes : Object.values(episodes).map(value => value);
}

function hasActiveManualSearch(data) {
    return episodeListFromStatus(data).some(episode => {
        const status = (episode.searchstatus || '').toLowerCase();
        return status === 'searching' || status === 'queued';
    });
}

function scheduleManualSearchPoll(delay) {
    clearTimeout(manualSearchPollTimer);
    manualSearchPollingStopped = false;
    manualSearchPollTimer = setTimeout(checkManualSearches, delay);
}

function resumeManualSearchPolling() {
    manualSearchIdleStreak = 0;
    scheduleManualSearchPoll(1000);
}

function checkManualSearches() {
    if (document.hidden) {
        scheduleManualSearchPoll(15_000);
        return;
    }

    const showId = $('#showID').val();
    const url = showId ? searchStatusUrl + '?show=' + showId : searchStatusUrl;
    $.ajax({
        url,
        success(data) {
            updateImages(data);
            if (hasActiveManualSearch(data)) {
                manualSearchIdleStreak = 0;
                scheduleManualSearchPoll(5000);
                return;
            }

            manualSearchIdleStreak += 1;
            if (manualSearchIdleStreak >= manualSearchIdleStopAfter) {
                manualSearchPollingStopped = true;
                return;
            }

            scheduleManualSearchPoll(15_000);
        },
        error() {
            scheduleManualSearchPoll(30_000);
        },
        type: 'GET',
        dataType: 'json',
        timeout: 15_000, // Timeout every 15 secs
    });
}

$(document).ready(checkManualSearches);
document.addEventListener('visibilitychange', () => {
    if (document.hidden || manualSearchPollingStopped) {
        return;
    }

    scheduleManualSearchPoll(1000);
});

{
    let stupidOptions;
    function manualSearch() {
        const parent = selectedEpisode.parent();

        // Create var for anchor
        const link = selectedEpisode;

        // Create var for img under anchor and set options for the loading gif
        const icon = selectedEpisode.children('span');
        icon.prop('title', _('Loading'));
        icon.prop('alt', _('Loading'));
        icon.prop('class', stupidOptions.loadingClass);

        let url = selectedEpisode.prop('href');

        if (isFailedDownload === false) {
            url = url.replace('retryEpisode', 'searchEpisode');
        }

        url = url + '&downCurQuality=' + (isQualityDownload ? '1' : '0');

        $.getJSON(url, data => {
            let imageName = null;
            let imageResult = null;
            // If they failed then just put the red X
            if (data.result.toLowerCase() === 'failure') {
                imageName = stupidOptions.noImage;
                imageResult = _('Failed');
            } else {
                // Queued behind another search job — clock icon, keep polling
                if (data.queued && data.blocked_by) {
                    imageName = stupidOptions.queuedClass;
                    imageResult = _('Queued') + ' (' + data.blocked_by + ' ' + _('search running') + ')';
                } else {
                    imageName = stupidOptions.loadingClass;
                    imageResult = _('Searching');
                }

                parent.siblings('.col-status').html('<span class="status pill-wanted">' + imageResult + '</span>');
                // Only if the queuing was successful, disable the onClick event of the loading image
                disableLink(link);
                resumeManualSearchPolling();
            }

            // Put the corresponding image as the result of queuing of the manual search
            icon.prop('title', imageResult);
            icon.prop('alt', imageResult);
            icon.prop('class', imageName);
        });

        // Don't follow the link
        return false;
    }

    $.ajaxEpSearch = {
        defaults: {
            size: 16,
            colorRow: false,
            loadingClass: 'loading-spinner16',
            queuedClass: 'displayshow-icon-clock',
            noImage: 'displayshow-icon-disable',
            yesImage: 'displayshow-icon-enable',
        },
    };

    $.fn.ajaxEpSearch = function (options) {
        stupidOptions = $.extend({}, $.ajaxEpSearch.defaults, options);

        // Delegated so rows appended by the displayShow batch loader keep search and retry.
        $(document).off('click.ajaxEpSearch', '.epSearch, .epRetry').on('click.ajaxEpSearch', '.epSearch, .epRetry', function (event) {
            event.preventDefault();

            // Check if we have disabled the click
            if ($(this).prop('enableClick') === '0') {
                return false;
            }

            selectedEpisode = $(this);

            if ($(this).hasClass('epRetry')) {
                $('#manualSearchModalFailed').modal('show');
            } else if ($(this).parent().parent().children('.col-status').children('.quality').length > 0) {
                $('#manualSearchModalQuality').modal('show');
            } else {
                manualSearch();
            }
        });

        $('#manualSearchModalFailed .btn').off('click.ajaxEpSearch').on('click.ajaxEpSearch', function () {
            isFailedDownload = ($(this).text().toLowerCase() === 'yes');
            $('#manualSearchModalQuality').modal('show');
        });

        $('#manualSearchModalQuality .btn').off('click.ajaxEpSearch').on('click.ajaxEpSearch', function () {
            isQualityDownload = ($(this).text().toLowerCase() === 'yes');
            manualSearch();
        });
    };
}
