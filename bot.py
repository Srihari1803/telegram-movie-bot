def handle_message(message: dict) -> None:
    chat_id = message.get("chat", {}).get("id")
    text = (message.get("text") or "").strip()
    if not isinstance(chat_id, int) or not text:
        return

    LOGGER.info("Received message from %s: %s", chat_id, text)
    command, _, argument = text.partition(" ")
    command = command.lstrip("/").split("@", 1)[0].lower()

    # Check for password prompts
    pending = _pending_passwords.get(chat_id)
    if pending:
        pending_command, created_at = pending
        if time.time() - created_at >= PASSWORD_PROMPT_TTL:
            _pending_passwords.pop(chat_id, None)
            send(chat_id, "Password prompt expired.")
            return
        _pending_passwords.pop(chat_id, None)
        if MASTER_DELETE_PASSWORD and hmac.compare_digest(text, MASTER_DELETE_PASSWORD):
            delete_for_master(chat_id, pending_command)
        else:
            send(chat_id, "Password required or invalid password.")
        return

    if command in {"start", "help"}:
        send(chat_id, "🎥 Welcome to the Movie Bot!\n\nSend me a movie or TV show title to search across all configured sites.\nChoose a category below or just type a title.", home_markup())
        return

    if command == "about":
        send(chat_id, "⚡ Direct Link Scraper\n\nThis bot searches configured movie sites directly to find the exact movie page link you need, avoiding fake links and homepages.")
        return

    if command == "favorites":
        rows = list_favorites(chat_id)
        reply = "\n".join(f"{escape(title)}\n{url}" for title, url in rows) or "No favorites yet."
        send(chat_id, reply)
        return

    if command == "history":
        rows = list_history(chat_id)
        reply = "\n".join(f"{escape(category)}: {escape(title)}" for title, category in rows) or "No search history yet."
        send(chat_id, reply)
        return

    if command == "favorite":
        if "|" not in argument:
            send(chat_id, "Usage: /favorite <title> | <url>")
            return
        title, url = (part.strip() for part in argument.split("|", 1))
        if not title or not valid_site(url):
            send(chat_id, "Provide a title and valid http(s) URL.")
            return
        save_favorite(chat_id, title, url)
        send(chat_id, "Saved to favorites.")
        return

    if command in {"deletecache", "deletestorage", "deleteall"}:
        if chat_id != MASTER_CHAT_ID:
            send(chat_id, "This command is restricted.")
            return
        if not argument.strip():
            _pending_passwords[chat_id] = (command, time.time())
            send(chat_id, "Send the password in your next message.")
            return
        if not MASTER_DELETE_PASSWORD or not hmac.compare_digest(argument.strip(), MASTER_DELETE_PASSWORD):
            send(chat_id, "Password required or invalid password.")
            return
        delete_for_master(chat_id, command)
        return

    if command == "masterstatus":
        if chat_id != MASTER_CHAT_ID:
            return
        send(chat_id, "Bot is running.\nSearch: Direct Site Scraper\nBackend: " + ("Supabase" if supabase_enabled() else "local SQLite"))
        return

    category = "tv" if command == "tv" else "movie"
    if command in {"movie", "tv"}:
        _search_modes[chat_id] = category
        title = argument.strip()
    else:
        title = text

    if not title:
        _search_modes[chat_id] = category
        send(chat_id, f"Send a {category} title to search.", home_markup())
        return

    year_match = re.search(r"\b(19|20)\d{2}\b", title)
    if year_match:
        year = year_match.group(0)
        title = title.replace(year, "").strip()
    else:
        year = ""

    secret_code = encode_search_term(title)
    
    try:
        msg_data = telegram("sendMessage", 
                            chat_id=chat_id, 
                            text=f"⚡ [ SYSTEM INITIATED ]\n\n🔐 Decrypting target signature:\n<code>{secret_code}</code>", 
                            parse_mode="HTML")
        msg_id = msg_data.get("message_id")
        
        telegram("editMessageText", chat_id=chat_id, message_id=msg_id, 
                 text=f"⚡ [ SCANNING DATABASE ]\n\n🔐 Target signature:\n<code>{secret_code}</code>\n\n🔄 Bypassing secure nodes...", 
                 parse_mode="HTML")
    except Exception as e:
        LOGGER.error(f"Failed to send hacker UI: {e}")
        # Fallback simple message if HTML parsing fails
        msg_data = send(chat_id, f"Searching for {title}...")
        msg_id = msg_data.get("message_id")

    start_time = time.time()

    try:
        results = search_all_sites(title)
        save_history(chat_id, title, category)

        search_time = time.time() - start_time

        try:
            telegram("deleteMessage", chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass

        if not results:
            send(chat_id, "❌ No matching titles found on any of the configured sites.")
            return

        parsed_results = []
        for s, u, l in results:
            clean_label = clean_movie_label(l, title)
            label_years = extract_years(clean_label)
            found_year = list(label_years)[0] if label_years else ""
            
            parsed_results.append({
                "site": s, "url": u, "title": clean_label,
                "year": found_year
            })

        unique_years = set(r["year"] for r in parsed_results if r["year"])
        
        if not year and len(unique_years) > 1:
            questions = [(f"📅 Year: {y}", f"filter_year:{y}") for y in sorted(unique_years)]
            
            session = SearchSession(query=title, media_type=category, results=parsed_results, page=-1, search_time=search_time)
            _search_sessions[chat_id] = session
            
            msg_text = f'⚠️ Multiple years found for: "{title}"\n\nPlease select the correct year to narrow the search:'
                
            telegram("sendMessage", chat_id=chat_id, text=msg_text, reply_markup=ask_question_markup(questions))
            return

        session = SearchSession(query=title, media_type=category, results=parsed_results, search_time=search_time)
        _search_sessions[chat_id] = session
        send_result_page(chat_id, session, 0)

    except Exception as exc:
        LOGGER.exception("Search failed")
        send(chat_id, f"An error occurred: {str(exc)}")
