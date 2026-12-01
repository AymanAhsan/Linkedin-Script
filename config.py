from urllib.parse import quote

base_url = "https://www.linkedin.com/search/results/people/?keywords="

def link_builder(target_companies, titles, connected=False):
    """
    Builds a list of LinkedIn search URLs based on target companies and job titles.

    Args:
        target_companies (list): List of target company names.
        titles (list): List of job titles.
    Returns:
        str: A LinkedIn search URL.
    """

    url = base_url

    if target_companies and titles:
        # Create a search query for each combination of company and title
        search_queries = [f"{title} {company}" for company in target_companies for title in titles]
        # Join the queries with ' OR ' to create a single search string
        search_string = " OR ".join(search_queries)
        url += quote(search_string)

    if connected:
        url += "&connectionOf=me"
    return url


_FIRST_DEGREE_SEARCH_TEMPLATE = (
    "https://www.linkedin.com/search/results/people/"
    "?keywords={keywords}&origin=GLOBAL_SEARCH_HEADER&network=%5B%22F%22%5D"
    "&page={page}&spellCorrectionEnabled=true&prioritizeMessage=false"
)


def first_degree_search_url(keywords: str, page: int = 1) -> str:
    """Search URL for 1st-degree connections matching `keywords`.

    network=%5B%22F%22%5D is LinkedIn's own "1st degree connections" filter
    (network=["F"] URL-encoded) -- the same one the search UI's "Connections"
    checkbox sets -- so this only ever surfaces people already connected,
    never a fresh Connect target.
    """
    return _FIRST_DEGREE_SEARCH_TEMPLATE.format(keywords=quote(keywords), page=page)