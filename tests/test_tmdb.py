import unittest
from unittest.mock import patch

import bot


class TmdbSearchTests(unittest.TestCase):
    def test_normalize_movie_and_tv_results(self):
        movies = bot.normalize_tmdb_results(
            {
                "results": [
                    {
                        "id": 11,
                        "title": "Example Movie",
                        "release_date": "2024-01-02",
                        "overview": "A plot.",
                        "vote_average": 7.25,
                    },
                    {"id": "invalid", "title": "Ignored"},
                ]
            },
            "movie",
        )
        shows = bot.normalize_tmdb_results(
            {
                "results": [
                    {
                        "id": 22,
                        "name": "Example Show",
                        "first_air_date": "2021-08-03",
                    }
                ]
            },
            "tv",
        )

        self.assertEqual(len(movies), 1)
        self.assertEqual(movies[0]["year"], "2024")
        self.assertEqual(movies[0]["rating"], 7.25)
        self.assertEqual(shows[0]["title"], "Example Show")
        self.assertEqual(shows[0]["year"], "2021")
        self.assertEqual(shows[0]["media_type"], "tv")

    @patch("bot.store_cached_payload")
    @patch("bot.cached_payload", return_value=None)
    @patch("bot.tmdb_request")
    def test_search_uses_tmdb_and_normalizes_results(
        self,
        tmdb_request,
        _cached_payload,
        _store_cached_payload,
    ):
        tmdb_request.return_value = {
            "results": [
                {"id": 5, "title": "Arrival", "release_date": "2016-11-11"}
            ]
        }

        results = bot.search("  Arrival  ", "movie", "US")

        self.assertEqual(results[0]["title"], "Arrival")
        tmdb_request.assert_called_once_with(
            "/search/movie",
            {
                "language": bot.TMDB_LANGUAGE,
                "query": "Arrival",
                "page": "1",
                "include_adult": "false",
                "region": "US",
            },
        )

    @patch("bot.store_cached_payload")
    @patch("bot.cached_payload", return_value=None)
    @patch("bot.tmdb_request")
    def test_trending_search_omits_title_query(
        self,
        tmdb_request,
        _cached_payload,
        _store_cached_payload,
    ):
        tmdb_request.return_value = {"results": []}

        bot.search("", "tv", "US", endpoint="/trending/tv/week")

        tmdb_request.assert_called_once_with(
            "/trending/tv/week",
            {"language": bot.TMDB_LANGUAGE},
        )

    @patch("bot.store_cached_payload")
    @patch("bot.cached_payload", return_value=None)
    @patch("bot.tmdb_request")
    def test_watch_providers_group_and_validate_official_url(
        self,
        tmdb_request,
        _cached_payload,
        _store_cached_payload,
    ):
        tmdb_request.return_value = {
            "results": {
                "US": {
                    "link": "https://example.com/redirect",
                    "flatrate": [
                        {"provider_name": "Example+"},
                        {"provider_name": "Example+"},
                    ],
                    "rent": [{"provider_name": "RentCo"}],
                }
            }
        }

        result = bot.watch_providers("movie", 42, "US")

        self.assertEqual(result["providers"]["flatrate"], ["Example+"])
        self.assertEqual(result["providers"]["rent"], ["RentCo"])
        self.assertEqual(
            result["link"],
            "https://www.themoviedb.org/movie/42/watch?locale=US",
        )

    def test_result_menu_has_select_and_pagination_callbacks(self):
        session = bot.SearchSession(
            query="Example",
            media_type="movie",
            results=[
                {
                    "id": index,
                    "title": f"Title {index}",
                    "year": "2024",
                    "rating": 7.0,
                }
                for index in range(6)
            ],
            region="US",
        )

        markup = bot.result_page_markup(session, 0)
        callbacks = [
            row[0]["callback_data"]
            for row in markup["inline_keyboard"]
            if row[0].get("callback_data", "").startswith("select:")
        ]

        self.assertEqual(callbacks, [f"select:{index}" for index in range(5)])
        self.assertIn(
            "results:1",
            [button["callback_data"] for button in markup["inline_keyboard"][-2]],
        )


if __name__ == "__main__":
    unittest.main()
