import globals from 'globals';

const xoConfig = [
    {
        ignores: [
            '**/vendor.min.js',
            '**/vendor-core.min.js',
            '**/vendor-extra.min.js',
            'lib/**/*',
            'Gruntfile.js',
            'sickchill/gui/slick/js/lib/**',
            'tests/js/index.js',
            'frontend/**/templates/**',
            'sickchill/gui/slick/css/**',
            'sickchill/locale/**',
            '**/*.md',
        ],
    },
    {
        space: 4,
        rules: {
            'unicorn/filename-case': 'off',
            'unicorn/prefer-node-append': 'off',
            'unicorn/prefer-global-this': 'off',
            'unicorn/expiring-todo-comments': 'off',
            'unicorn/no-immediate-mutation': 'off',
            'unicorn/no-array-sort': 'off',
            'require-unicode-regexp': 'off',
            '@stylistic/curly-newline': 'off',
            'max-lines': 'off',
            // Numbered groups are used as match[1]/match[2] throughout the GUI JS.
            'regexp/prefer-named-capture-group': 'off',
            // Number.parseInt(x, 10) is kept: Number(x) is NaN on trailing junk.
            'unicorn/prefer-number-coercion': 'off',
            // Treats path strings and callbacks as booleans and wants is- prefixes.
            'unicorn/consistent-boolean-name': 'off',
            // Gettext shims on window._ / gt / _n, and window.location during restart.
            'unicorn/no-global-object-property-assignment': 'off',
            // Reordering && can skip later checks that have side effects.
            'unicorn/prefer-simple-condition-first': 'off',
            // Pulling _() outside a ternary breaks gettext message extraction.
            'unicorn/prefer-minimal-ternary': 'off',
            // GUI regexes run on trusted UI/status strings, not untrusted input.
            'regexp/no-super-linear-backtracking': 'off',
            'regexp/no-super-linear-move': 'off',
        },
        languageOptions: {
            globals: {
                ...globals.browser,
                _: 'readonly',
                scRoot: 'readonly',
                jQuery: 'readonly',
                $: 'readonly',
                metaToBool: 'readonly',
                getMeta: 'readonly',
                PNotify: 'readonly',
                themeSpinner: 'readonly',
                anonURL: 'readonly',
                Gettext: 'readonly',
                gt: 'readonly',
                _n: 'readonly',
                latinize: 'readonly',
                scDefaultPage: 'readonly',
                scPID: 'writable',
                loading: 'readonly',
                configSuccess: 'readonly',
                bindMasonryImageLayout: 'readonly',
                installGettext: 'readonly',
                shouldSkipLocaleFetch: 'readonly',
                startSickchillUi: 'readonly',
                isMeta: 'readonly',
                notifyModal: 'readonly',
                shiftReturn: 'readonly',
                initConfigComponentTabs: 'readonly',
                persistConfigTabHash: 'readonly',
                SICKCHILL: 'writable',
                __: 'readonly',
            },
        },
    },
    {
        // Jed/gettext JSON uses an empty "" key for domain/plural_forms/lang metadata.
        files: '**/LC_MESSAGES/messages.json',
        rules: {
            'json/no-empty-keys': 'off',
        },
    },
    {
        // Jinja uses the same delimiters as Nunjucks. Quotes inside {{ out(...) }}
        // are the message expression, not extra HTML attributes.
        files: ['sickchill/gui/slick/views/**/*.html'],
        rules: {
            // These match the existing page templates. Changing them would change the text,
            // layout, or control behavior those templates already shipped.
            '@html-eslint/element-newline': 'off',
            '@html-eslint/indent': 'off',
            '@html-eslint/no-aria-hidden-on-focusable': 'off',
            '@html-eslint/no-duplicate-attrs': 'off',
            '@html-eslint/no-duplicate-id': 'off',
            '@html-eslint/no-inline-styles': 'off',
            '@html-eslint/no-invalid-attr-value': 'off',
            '@html-eslint/no-multiple-h1': 'off',
            '@html-eslint/no-nested-interactive': 'off',
            '@html-eslint/no-obsolete-attrs': 'off',
            '@html-eslint/no-skip-heading-levels': 'off',
            '@html-eslint/require-closing-tags': 'off',
            '@html-eslint/require-content': 'off',
            '@html-eslint/require-explicit-size': 'off',
            '@html-eslint/require-img-alt': 'off',
            '@html-eslint/require-input-label': 'off',
            '@html-eslint/require-li-container': 'off',
            '@html-eslint/require-meta-description': 'off',
            '@html-eslint/require-open-graph-protocol': 'off',
            '@html-eslint/sort-attrs': 'off',
            '@html-eslint/use-baseline': 'off',
        },
        languageOptions: {
            parserOptions: {
                templateEngineSyntax: [
                    {open: '{{', close: '}}'},
                    {
                        open: '{%',
                        close: '%}',
                        branch: {
                            start: /^\s*-?\s*if\b/,
                            continue: /^\s*-?\s*(elif|else)\b/,
                            end: /^\s*-?\s*endif\b/,
                            blockOpen: /^\s*-?\s*(for|block|macro|call|set)\b/,
                            blockClose: /^\s*-?\s*end(for|block|macro|call|set)\b/,
                        },
                    },
                    {open: '{#', close: '#}', isComment: true},
                ],
            },
        },
    },
    {
        files: 'package.json',
        rules: {
            // CommonJS/Grunt tree; "type": "module" would change load semantics.
            'package-json/prefer-type-module': 'off',
            'package-json/require-engines': 'off',
            'package-json/sort-properties': 'off',
            'package-json/prefer-shorthand': 'off',
            'package-json/dependency-version-range': 'off',
        },
    },
];

export default xoConfig;
