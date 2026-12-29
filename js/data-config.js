/**
 * Data Source Configuration
 *
 * NOTE: this file is NOT generated. Earlier revisions implied it was
 * auto-generated and injected by GitHub Actions, which led to a broken
 * site: when the injection step did not run (a cancelled workflow, or a
 * run where deduplication skipped the later steps), the placeholder text
 * below was deployed verbatim and every data request 404'd, leaving the
 * page stuck on "Loading papers...".
 *
 * The values are therefore hardcoded. If this repository is renamed or
 * transferred, update repoOwner/repoName here. The CI injection step no
 * longer touches this file.
 */

const DATA_CONFIG = {
    /**
     * GitHub repository owner (username)
     */
    repoOwner: 'Hsintao',

    /**
     * GitHub repository name
     */
    repoName: 'daily-arXiv-ai-enhanced',

    /**
     * Data branch name
     * Default: 'data'
     */
    dataBranch: 'data',

    /**
     * Check whether local preview data should be preferred
     * @returns {boolean}
     */
    isLocalPreview: function() {
        if (typeof window === 'undefined' || !window.location) return false;
        const params = new URLSearchParams(window.location.search);
        if (params.get('source') === 'remote') return false;
        const host = window.location.hostname;
        return host === 'localhost' || host === '127.0.0.1' || host === '0.0.0.0';
    },

    /**
     * Get the base URL for raw GitHub content from data branch
     * @returns {string} Base URL for raw GitHub content
     */
    getDataBaseUrl: function() {
        return `https://raw.githubusercontent.com/${this.repoOwner}/${this.repoName}/${this.dataBranch}`;
    },

    /**
     * Get the full URL for a data file
     * @param {string} filePath - Relative path to the data file (e.g., 'data/2025-01-01.jsonl')
     * @returns {string} Full URL to the data file
     */
    getDataUrl: function(filePath) {
        return `${this.getDataBaseUrl()}/${filePath}`;
    },

    /**
     * Fetch a data file, checking `.local_preview/` first on localhost and falling back to remote.
     * @param {string} filePath
     * @returns {Promise<Response>}
     */
    fetchData: async function(filePath) {
        if (this.isLocalPreview()) {
            try {
                const localResp = await fetch(`.local_preview/${filePath}`, { cache: 'no-cache' });
                if (localResp.ok) {
                    return localResp;
                }
            } catch (e) {
                // Fall back to remote data branch
            }
        }
        return fetch(this.getDataUrl(filePath));
    }
};
