    if not title:
        send(chat_id, "Send a movie title to search.", home_markup())
        return

    if not SITES:
        send(chat_id, "No sites are configured. Add entries to sites.json.")
        return

    send(chat_id, f'Searching configured sites for "{title}"...')

    try:
        results = search_all_sites(title)
        save_history(chat_id, title, "search")
    except Exception as exc:
        LOGGER.exception("Search crashed")
        send(chat_id, "Search failed. Please try again.")
        return

    if not results:
        send(chat_id, "No matching pages found on the configured sites.")
        return

    # Store as a session so the callback handlers keep working
    session = SearchSession(
        query=title,
        media_type="movie",
        results=[
            {"site": s, "url": u, "label": l, "title": l}
            for s, u, l in results
        ],
        region=get_chat_region(chat_id),
    )
    _search_sessions[chat_id] = session
    send_result_page(chat_id, session, 0)
