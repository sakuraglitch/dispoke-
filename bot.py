import discord
from discord.ext import commands, tasks
from discord import app_commands
import random
from datetime import datetime, timedelta, timezone
import os
import uuid
import asyncio
import json
import re
from typing import Optional
import traceback
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv('DISCORD_BOT_TOKEN')
DATA_FILE = "data.json"
POKEMON_DATA_FILE = os.path.join("data", "pokemon_list.json")

if not DISCORD_TOKEN:
    print("Error: DISCORD_BOT_TOKEN not found in .env file")
    print("Please create a .env file with: DISCORD_BOT_TOKEN=your_bot_token_here")
    exit(1)


# Catch Button View for spawned Pokemon
class CatchButton(discord.ui.View):
    def __init__(self, bot, pokemon_name, is_shiny=False):
        super().__init__(timeout=None)  # persist until next spawn/catch
        self.bot = bot
        self.pokemon_name = pokemon_name
        self.is_shiny = is_shiny
        self.caught = False
        self.catcher = None
        self.message = None

    @discord.ui.button(label="Catch!", style=discord.ButtonStyle.green, emoji="🎯")
    async def catch_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.message and self.message.id not in self.bot.active_pokemon:
            await interaction.response.send_message("This Pokemon has already been caught!", ephemeral=True)
            return
        if self.caught:
            await interaction.response.send_message("This Pokémon has already been caught!", ephemeral=True)
            return

        self.caught = True
        self.catcher = interaction.user
        button.disabled = True
        button.label = f"Caught by {interaction.user.display_name}!"
        button.style = discord.ButtonStyle.gray

        guild_id = interaction.guild.id if interaction.guild else "global"
        guild_id = self.bot._ensure_guild(guild_id)
        user_data = self.bot._ensure_user_data(guild_id, interaction.user.id)

        ivs = self.bot.generate_ivs()
        pokemon_id = self.bot._generate_pokemon_id()
        level = random.randint(self.bot.catch_level_min, self.bot.catch_level_max)
        max_hp = self.bot._battle_stats({"level": level, "ivs": ivs}).get("hp", 0)
        self.bot.caught_pokemon[guild_id][interaction.user.id].append({
            "id": pokemon_id,
            "name": self.pokemon_name,
            "ivs": ivs,
            "level": level,
            "xp": 0,
            "shiny": self.is_shiny,
            "current_hp": max_hp,
            "nickname": None,
            "favorite": False,
        })
        if user_data.get("selected_id") is None:
            user_data["selected_id"] = pokemon_id
        unlocked = self.bot._record_catch(user_data, self.is_shiny)
        self.bot._save_data()
        if self.message:
            self.bot.active_pokemon.pop(self.message.id, None)

        iv_total = sum(ivs.values())
        achievement_text = ""
        if unlocked:
            names = ", ".join(a["name"] for a in unlocked)
            achievement_text = f"\nAchievements unlocked: {names}"
        await interaction.response.edit_message(view=self)
        shiny_prefix = "✨ " if self.is_shiny else ""
        await interaction.followup.send(
            f"{shiny_prefix}🎯 {interaction.user.mention} caught **{self.pokemon_name}**!\n"
            f"Level: {level} | IV Total: {iv_total}/186 | ID: `{pokemon_id}`{achievement_text}"
        )
        self.stop()

    async def on_timeout(self):
        # No auto-runaway; leave the spawn until caught or replaced by next spawn
        pass


class PokemonBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.messages = True
        intents.guilds = True
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix="!", intents=intents, case_insensitive=True)

        self.pokemon_list, self.pokemon_shiny = self._initialize_pokemon_list()
        self.limited_edition_pokemon = self._initialize_limited_pokemon()
        self.rarity = self._initialize_rarity()
        self.evolutions = self._initialize_evolutions()
        self.caught_pokemon = {}  # guild_id -> user_id -> list
        self.users_data = {}  # guild_id -> user_id -> data
        self.active_pokemon = {}
        self.market_listings = {}  # guild_id -> listings
        self.auctions = {}  # guild_id -> auctions
        self.trade_requests = {}  # guild_id -> trades
        self.pending_battles = {}  # guild_id -> pending battle requests
        self.spawn_channels = {}  # guild_id -> [channel_ids]
        self.data_file = DATA_FILE
        self.next_pokemon_id = 1
        self.next_listing_id = 1
        self.next_auction_id = 1
        self.activity_counts = {}
        self.last_spawn_times = {}
        self.last_xp_times = {}
        self.spawn_interval_minutes = 30
        self.activity_threshold = 15
        self.activity_cooldown_minutes = 5
        self.spawn_window_start = 0  # hour 0-23
        self.spawn_window_end = 24  # hour 0-24 (exclusive)
        self.max_concurrent_spawns = 3
        self.shiny_odds = 8192
        self.enable_limited_spawns = True

        self.daily_min = 50
        self.daily_max = 150
        self.train_cost = 25
        self.heal_cost = 50
        self.train_xp_min = 30
        self.train_xp_max = 60
        self.starting_balance = 100
        self.catch_level_min = 1
        self.catch_level_max = 100
        self.iv_min = 0
        self.iv_max = 31
        self.xp_multiplier = 1.0
        self.enable_evolution = True

        self.listing_tax_percent = 0  # percent taken from seller on sale
        self.min_auction_bid = 10
        self.auction_duration_hours = 24
        self.max_listings_per_user = 20
        self.max_auctions_per_user = 10

        self.max_spawn_channels_per_guild = 5
        self.auto_add_spawn_on_join = True

        self.enable_battles = True
        self.battle_reward = 25
        self.enable_quests = True
        self.event_name = ""
        self.event_description = ""
        self.event_xp_multiplier = 1.0

        self.shop_items = {
            "incense": {"price": 500, "description": "Spawn a Pokemon in this channel."},
            "redeem": {"price": 1000, "description": "Force a random spawn in this channel."},
            "rare_candy": {"price": 150, "description": "Give 100 XP to a Pokemon."},
        }

        self._load_data()
        self._backfill_pokemon_ids()
        self._sanitize_data()

    def _initialize_pokemon_list(self):
        try:
            with open(POKEMON_DATA_FILE, "r", encoding="utf-8") as f:
                entries = json.load(f)
            normals = {}
            shinies = {}
            for entry in entries:
                name = entry.get("name")
                # Force shiny sprites if available; fall back to normal
                url = entry.get("shiny_sprite_url") or entry.get("sprite_url")
                shiny_url = entry.get("shiny_sprite_url") or entry.get("sprite_url")
                if not name or not url:
                    continue
                normals[name] = url
                shinies[name] = shiny_url or url
            return normals, shinies
        except Exception as e:
            print(f"Error loading pokemon list from {POKEMON_DATA_FILE}: {e}")
            normals = {
                "Bulbasaur": "https://img.pokemondb.net/sprites/home/normal/bulbasaur.png",
                "Charmander": "https://img.pokemondb.net/sprites/home/normal/charmander.png",
                "Squirtle": "https://img.pokemondb.net/sprites/home/normal/squirtle.png",
                "Pikachu": "https://img.pokemondb.net/sprites/home/normal/pikachu.png",
                "Eevee": "https://img.pokemondb.net/sprites/home/normal/eevee.png",
            }
            return normals, normals.copy()

    def _initialize_limited_pokemon(self):
        return {
            "Colored Bulbasaur OG": {
                "sprite_url": "https://img.pokemondb.net/sprites/red-blue/normal/bulbasaur-color.png",
                "expiration_date": datetime(2026, 3, 11),
            },
            "Yellow Bulbasaur BW": {
                "sprite_url": "https://img.pokemondb.net/sprites/yellow/normal/bulbasaur.png",
                "expiration_date": datetime(2026, 3, 11),
            },
            "Colored Bulbasaur Yellow": {
                "sprite_url": "",
                "expiration_date": datetime(2026, 3, 11),
            },
            "Shiny Charizard Gen 2": {
                "sprite_url": "https://img.pokemondb.net/sprites/gold/shiny/charizard.png",
                "expiration_date": datetime(2026, 3, 11),
            },
            "Shiny Bulbasaur Animated": {
                "sprite_url": "https://img.pokemondb.net/sprites/black-white/anim/shiny/bulbasaur.gif",
                "expiration_date": datetime(2026, 3, 11),
            },
            # Custom Skitty variants
            "Skitty_Vaporeon": {
                "sprite_url": "https://i.imgur.com/SRvZQTX.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty_Yanma": {
                "sprite_url": "https://imgur.com/KQ8QmHu.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty_Girafarig": {
                "sprite_url": "https://imgur.com/nYMkVlG.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty_Glaceon": {
                "sprite_url": "https://imgur.com/EUa1bg2.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty_Mawile": {
                "sprite_url": "https://imgur.com/miHaawb.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty_Zorua": {
                "sprite_url": "https://imgur.com/IBCDQGc.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty_Bruxish": {
                "sprite_url": "https://imgur.com/qXuaouz.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty_Swirlix": {
                "sprite_url": "https://i.imgur.com/5gYWjX3.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty_Scraggy": {
                "sprite_url": "https://i.imgur.com/6Q6VuMu.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty_Cresselia": {
                "sprite_url": "https://i.imgur.com/foEIOmk.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty_Furfrou": {
                "sprite_url": "https://i.imgur.com/tzb0WX0.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "PinkyMascot": {
                "sprite_url": "https://imgur.com/RibYZ68.png",
                "expiration_date": datetime(2027, 1, 1),
            },
            "Skitty": {
                "sprite_url": "https://imgur.com/pdiuev0.png",
                "expiration_date": datetime(2027, 1, 1),
            }
        }

    def _initialize_rarity(self):
        base = {
            "OG Bulbasaur": 100,
            "Bulbasaur": 100,
            "Shiny Bulbasaur Old": 4096,
            "3rd Gen Bulbasaur": 250,
            "Shiny Bulbasaur 3rd gen": 4096,
            "Bulbasaur HGSS": 150,
            "Shiny Bulbasaur HGSS": 4096,
            "Shiny Bulbasaur Animated": 10000,
            "Bulbasaur XY": 200,
            "Shiny Bulbasaur XY": 4096,
            "Bulbasaur ORAS": 150,
            "Shiny Bulbasaur ORAS": 8192,
            "Bulbasaur Home": 101,
            "Ivysaur": 100,
            "Venusaur": 75,
            "Charmander": 151,
            "Charmeleon": 100,
            "Charizard": 500,
            "Squirtle": 100,
            "Wartortle": 100,
            "Blastoise": 75,
            "Pikachu": 90,
            "Jigglypuff": 100,
            "Meowth": 100,
            "Psyduck": 85,
            "Eevee": 70,
            "Colored Bulbasaur OG": 1000,
            "Yellow Bulbasaur BW": 200,
            "Colored Bulbasaur Yellow": 1300,
            "Shiny Charizard Gen 2": 8192,
        }

        # Add rarities for additional rare Pokémon (legendary/mythical lines) without overriding existing values.
        rare_overrides = {
            # Kanto
            "Mewtwo": 5000,
            "Mew": 8000,
            # Johto
            "Raikou": 4000, "Entei": 4000, "Suicune": 4000,
            "Lugia": 5000, "Ho-Oh": 5000, "Celebi": 8000,
            # Hoenn
            "Regirock": 3000, "Regice": 3000, "Registeel": 3000,
            "Latias": 4000, "Latios": 4000,
            "Kyogre": 6000, "Groudon": 6000, "Rayquaza": 6000,
            "Jirachi": 9000, "Deoxys": 9000,
            # Sinnoh
            "Uxie": 4000, "Mesprit": 4000, "Azelf": 4000,
            "Dialga": 6000, "Palkia": 6000, "Heatran": 3500,
            "Regigigas": 5000, "Giratina": 6500, "Cresselia": 3500,
            "Darkrai": 9000, "Shaymin": 9000, "Arceus": 12000,
            # Unova
            "Victini": 9000,
            "Cobalion": 4000, "Terrakion": 4000, "Virizion": 4000, "Keldeo": 7000,
            "Tornadus": 6000, "Thundurus": 6000, "Landorus": 6500,
            "Reshiram": 7000, "Zekrom": 7000, "Kyurem": 7000,
            "Genesect": 9000, "Meloetta": 9000,
            # Kalos
            "Xerneas": 8000, "Yveltal": 8000, "Zygarde": 7500, "Diancie": 9000, "Hoopa": 9000, "Volcanion": 9000,
            # Alola
            "Tapu Koko": 4500, "Tapu Lele": 4500, "Tapu Bulu": 4500, "Tapu Fini": 4500,
            "Cosmog": 5000, "Cosmoem": 5000, "Solgaleo": 8000, "Lunala": 8000, "Necrozma": 8500,
            "Magearna": 9000, "Marshadow": 9000, "Zeraora": 9000, "Meltan": 7000, "Melmetal": 9000,
            # Galar / Hisui
            "Zacian": 9000, "Zamazenta": 9000, "Eternatus": 9000,
            "Kubfu": 7000, "Urshifu": 8000, "Regieleki": 5000, "Regidrago": 5000,
            "Glastrier": 6000, "Spectrier": 6000, "Calyrex": 9000,
        }
        base.update(rare_overrides)

        for name in self.pokemon_list.keys():
            base.setdefault(name, 100)
        return base

    def _initialize_evolutions(self):
        # Simple level-based evolutions (extend as needed). Gmax/Mega not included.
        return {
            "Bulbasaur": {"evolves_to": "Ivysaur", "level": 16},
            "Ivysaur": {"evolves_to": "Venusaur", "level": 32},
            "Charmander": {"evolves_to": "Charmeleon", "level": 16},
            "Charmeleon": {"evolves_to": "Charizard", "level": 36},
            "Squirtle": {"evolves_to": "Wartortle", "level": 16},
            "Wartortle": {"evolves_to": "Blastoise", "level": 36},
            "Caterpie": {"evolves_to": "Metapod", "level": 7},
            "Metapod": {"evolves_to": "Butterfree", "level": 10},
            "Weedle": {"evolves_to": "Kakuna", "level": 7},
            "Kakuna": {"evolves_to": "Beedrill", "level": 10},
            "Pidgey": {"evolves_to": "Pidgeotto", "level": 18},
            "Pidgeotto": {"evolves_to": "Pidgeot", "level": 36},
            "Rattata": {"evolves_to": "Raticate", "level": 20},
            "Spearow": {"evolves_to": "Fearow", "level": 20},
            "Ekans": {"evolves_to": "Arbok", "level": 22},
            "Sandshrew": {"evolves_to": "Sandslash", "level": 22},
            "Poliwag": {"evolves_to": "Poliwhirl", "level": 25},
            "Abra": {"evolves_to": "Kadabra", "level": 16},
            "Machop": {"evolves_to": "Machoke", "level": 28},
            "Gastly": {"evolves_to": "Haunter", "level": 25},
            "Rhyhorn": {"evolves_to": "Rhydon", "level": 42},
            "Magikarp": {"evolves_to": "Gyarados", "level": 20},
            # Sample Galar starter
            "Grookey": {"evolves_to": "Thwackey", "level": 16},
            "Thwackey": {"evolves_to": "Rillaboom", "level": 35},
        }

    def _iter_all_pokemon_objects(self):
        for guild_pokemon in self.caught_pokemon.values():
            for pokemon_list in guild_pokemon.values():
                for pokemon in pokemon_list:
                    if isinstance(pokemon, dict):
                        yield pokemon

        for guild_listings in self.market_listings.values():
            for listing in guild_listings.values():
                if isinstance(listing, dict) and "pokemon" in listing and isinstance(listing["pokemon"], dict):
                    yield listing["pokemon"]

        for guild_auctions in self.auctions.values():
            for auction in guild_auctions.values():
                if isinstance(auction, dict) and "pokemon" in auction and isinstance(auction["pokemon"], dict):
                    yield auction["pokemon"]

        for guild_trades in self.trade_requests.values():
            for trade in guild_trades.values():
                if not isinstance(trade, dict):
                    continue
                if "pokemon_offered" in trade and isinstance(trade["pokemon_offered"], dict):
                    yield trade["pokemon_offered"]
                if trade.get("pokemon_requested") and isinstance(trade["pokemon_requested"], dict):
                    yield trade["pokemon_requested"]

    def _backfill_pokemon_ids(self):
        max_numeric = 0
        pokemon_entries = list(self._iter_all_pokemon_objects())

        for pokemon in pokemon_entries:
            if not isinstance(pokemon, dict):
                continue
            pid = str(pokemon.get("id", "")).strip()
            if pid.isdigit():
                max_numeric = max(max_numeric, int(pid))

        next_id = max(max_numeric + 1, self.next_pokemon_id)
        changed = False

        for pokemon in pokemon_entries:
            if not isinstance(pokemon, dict):
                continue
            pid = str(pokemon.get("id", "")).strip()
            if not pid.isdigit():
                pokemon["id"] = str(next_id)
                next_id += 1
                changed = True

            # Backfill leveling fields
            if "level" not in pokemon or not isinstance(pokemon.get("level"), int):
                pokemon["level"] = 1
                changed = True
            if "xp" not in pokemon or not isinstance(pokemon.get("xp"), int):
                pokemon["xp"] = 0
                changed = True
            if "shiny" not in pokemon:
                pokemon["shiny"] = False
                changed = True
            if not isinstance(pokemon.get("ivs"), dict):
                pokemon["ivs"] = self.generate_ivs()
                changed = True
            max_hp = self._battle_stats(pokemon).get("hp", 0)
            cur_hp = pokemon.get("current_hp")
            if not isinstance(cur_hp, int) or cur_hp < 0 or cur_hp > max_hp:
                pokemon["current_hp"] = max_hp
                changed = True
            if "nickname" not in pokemon:
                pokemon["nickname"] = None
                changed = True
            if "favorite" not in pokemon:
                pokemon["favorite"] = False
                changed = True

        self.next_pokemon_id = next_id
        if changed:
            self._save_data()

    def _generate_pokemon_id(self):
        new_id = str(self.next_pokemon_id)
        self.next_pokemon_id += 1
        return new_id

    def _generate_listing_id(self):
        new_id = str(self.next_listing_id)
        self.next_listing_id += 1
        return new_id

    def _generate_auction_id(self):
        new_id = str(self.next_auction_id)
        self.next_auction_id += 1
        return new_id

    def _load_data(self):
        if not os.path.exists(self.data_file):
            return

        try:
            with open(self.data_file, "r", encoding="utf-8") as f:
                data = json.load(f)

            # Detect legacy (non-guild) format and wrap it under "global"
            loaded_users = data.get("users_data", {})
            if not isinstance(loaded_users, dict):
                loaded_users = {}
            if loaded_users and all(isinstance(k, str) and k.isdigit() for k in loaded_users.keys()):
                loaded_users = {"global": loaded_users}

            loaded_pokemon = data.get("caught_pokemon", {})
            if not isinstance(loaded_pokemon, dict):
                loaded_pokemon = {}
            if loaded_pokemon and all(isinstance(k, str) and k.isdigit() for k in loaded_pokemon.keys()):
                loaded_pokemon = {"global": loaded_pokemon}

            loaded_spawn = data.get("spawn_channels", {})
            if not isinstance(loaded_spawn, dict):
                loaded_spawn = {}
            if isinstance(loaded_spawn, list):
                loaded_spawn = {"global": loaded_spawn}

            loaded_listings = data.get("market_listings", {})
            if not isinstance(loaded_listings, dict):
                loaded_listings = {}
            if loaded_listings and all(isinstance(k, str) and len(k) > 12 for k in loaded_listings.keys()):
                loaded_listings = {"global": loaded_listings}

            loaded_trades = data.get("trade_requests", {})
            if not isinstance(loaded_trades, dict):
                loaded_trades = {}
            if loaded_trades and all(isinstance(k, str) and k.isdigit() for k in loaded_trades.keys()):
                loaded_trades = {"global": loaded_trades}

            loaded_auctions = data.get("auctions", {})
            if not isinstance(loaded_auctions, dict):
                loaded_auctions = {}
            if loaded_auctions and all(isinstance(k, str) and len(k) > 12 for k in loaded_auctions.keys()):
                loaded_auctions = {"global": loaded_auctions}

            self.users_data = {self._normalize_guild_key(k): v for k, v in loaded_users.items()}
            self.caught_pokemon = {self._normalize_guild_key(k): v for k, v in loaded_pokemon.items()}
            self.spawn_channels = {self._normalize_guild_key(k): v for k, v in loaded_spawn.items()}
            self.market_listings = {self._normalize_guild_key(k): v for k, v in loaded_listings.items()}
            self.trade_requests = {self._normalize_guild_key(k): v for k, v in loaded_trades.items()}
            self.auctions = {self._normalize_guild_key(k): self._deserialize_auctions(v) for k, v in loaded_auctions.items()}

            self.next_pokemon_id = int(data.get("next_pokemon_id", self.next_pokemon_id))
            self.next_listing_id = int(data.get("next_listing_id", self.next_listing_id))
            self.next_auction_id = int(data.get("next_auction_id", self.next_auction_id))
            self.spawn_interval_minutes = int(data.get("spawn_interval_minutes", self.spawn_interval_minutes))
            self.activity_threshold = int(data.get("activity_threshold", self.activity_threshold))
            self.activity_cooldown_minutes = int(data.get("activity_cooldown_minutes", self.activity_cooldown_minutes))
            self.spawn_window_start = int(data.get("spawn_window_start", self.spawn_window_start))
            self.spawn_window_end = int(data.get("spawn_window_end", self.spawn_window_end))
            self.max_concurrent_spawns = int(data.get("max_concurrent_spawns", self.max_concurrent_spawns))
            self.shiny_odds = int(data.get("shiny_odds", self.shiny_odds))
            self.enable_limited_spawns = bool(data.get("enable_limited_spawns", self.enable_limited_spawns))

            self.daily_min = int(data.get("daily_min", self.daily_min))
            self.daily_max = int(data.get("daily_max", self.daily_max))
            self.train_cost = int(data.get("train_cost", self.train_cost))
            self.heal_cost = int(data.get("heal_cost", self.heal_cost))
            self.train_xp_min = int(data.get("train_xp_min", self.train_xp_min))
            self.train_xp_max = int(data.get("train_xp_max", self.train_xp_max))
            self.starting_balance = int(data.get("starting_balance", self.starting_balance))
            self.catch_level_min = int(data.get("catch_level_min", self.catch_level_min))
            self.catch_level_max = int(data.get("catch_level_max", self.catch_level_max))
            self.iv_min = int(data.get("iv_min", self.iv_min))
            self.iv_max = int(data.get("iv_max", self.iv_max))
            self.xp_multiplier = float(data.get("xp_multiplier", self.xp_multiplier))
            self.enable_evolution = bool(data.get("enable_evolution", self.enable_evolution))

            self.listing_tax_percent = float(data.get("listing_tax_percent", self.listing_tax_percent))
            self.min_auction_bid = int(data.get("min_auction_bid", self.min_auction_bid))
            self.auction_duration_hours = int(data.get("auction_duration_hours", self.auction_duration_hours))
            self.max_listings_per_user = int(data.get("max_listings_per_user", self.max_listings_per_user))
            self.max_auctions_per_user = int(data.get("max_auctions_per_user", self.max_auctions_per_user))

            self.max_spawn_channels_per_guild = int(data.get("max_spawn_channels_per_guild", self.max_spawn_channels_per_guild))
            self.auto_add_spawn_on_join = bool(data.get("auto_add_spawn_on_join", self.auto_add_spawn_on_join))

            self.enable_battles = bool(data.get("enable_battles", self.enable_battles))
            self.battle_reward = int(data.get("battle_reward", self.battle_reward))
            self.enable_quests = bool(data.get("enable_quests", self.enable_quests))
            self.event_name = str(data.get("event_name", self.event_name))
            self.event_description = str(data.get("event_description", self.event_description))
            self.event_xp_multiplier = float(data.get("event_xp_multiplier", self.event_xp_multiplier))
        except Exception as e:
            print(f"Error loading saved data: {e}")

    def _save_data(self):
        self._sanitize_data()
        def safe_dict(val):
            return val if isinstance(val, dict) else {}
        data = {
            "users_data": {str(k): v for k, v in safe_dict(self.users_data).items()},
            "caught_pokemon": {str(k): v for k, v in safe_dict(self.caught_pokemon).items()},
            "spawn_channels": {str(k): v for k, v in safe_dict(self.spawn_channels).items()},
            "market_listings": {str(k): v for k, v in safe_dict(self.market_listings).items()},
            "trade_requests": {str(k): v for k, v in safe_dict(self.trade_requests).items()},
            "auctions": {str(k): self._serialize_auctions(safe_dict(v)) for k, v in safe_dict(self.auctions).items()},
            "next_pokemon_id": self.next_pokemon_id,
            "next_listing_id": self.next_listing_id,
            "next_auction_id": self.next_auction_id,
            "spawn_interval_minutes": self.spawn_interval_minutes,
            "activity_threshold": self.activity_threshold,
            "activity_cooldown_minutes": self.activity_cooldown_minutes,
            "spawn_window_start": self.spawn_window_start,
            "spawn_window_end": self.spawn_window_end,
            "max_concurrent_spawns": self.max_concurrent_spawns,
            "shiny_odds": self.shiny_odds,
            "enable_limited_spawns": self.enable_limited_spawns,

            "daily_min": self.daily_min,
            "daily_max": self.daily_max,
            "train_cost": self.train_cost,
            "heal_cost": self.heal_cost,
            "train_xp_min": self.train_xp_min,
            "train_xp_max": self.train_xp_max,
            "starting_balance": self.starting_balance,
            "catch_level_min": self.catch_level_min,
            "catch_level_max": self.catch_level_max,
            "iv_min": self.iv_min,
            "iv_max": self.iv_max,
            "xp_multiplier": self.xp_multiplier,
            "enable_evolution": self.enable_evolution,

            "listing_tax_percent": self.listing_tax_percent,
            "min_auction_bid": self.min_auction_bid,
            "auction_duration_hours": self.auction_duration_hours,
            "max_listings_per_user": self.max_listings_per_user,
            "max_auctions_per_user": self.max_auctions_per_user,

            "max_spawn_channels_per_guild": self.max_spawn_channels_per_guild,
            "auto_add_spawn_on_join": self.auto_add_spawn_on_join,

            "enable_battles": self.enable_battles,
            "battle_reward": self.battle_reward,
            "enable_quests": self.enable_quests,
            "event_name": self.event_name,
            "event_description": self.event_description,
            "event_xp_multiplier": self.event_xp_multiplier,
        }

        try:
            with open(self.data_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            print(f"Error saving data: {e}")

    def _serialize_auctions(self, auctions_dict=None):
        serialized = {}
        source = auctions_dict if auctions_dict is not None else self.auctions
        if not isinstance(source, dict):
            return serialized
        for auction_id, auction_data in source.items():
            try:
                serialized[auction_id] = {
                    "seller": auction_data["seller"],
                    "pokemon": auction_data["pokemon"],
                    "current_bid": auction_data["current_bid"],
                    "bidder": auction_data["bidder"],
                    "end_time": auction_data["end_time"].isoformat(),
                    "channel_id": auction_data.get("channel_id"),
                }
            except Exception:
                continue
        return serialized

    def _deserialize_auctions(self, auctions_blob):
        auctions = {}
        if not isinstance(auctions_blob, dict):
            return auctions
        for auction_id, auction_data in auctions_blob.items():
            try:
                end_time = datetime.fromisoformat(auction_data["end_time"])
                auctions[auction_id] = {
                    "seller": auction_data["seller"],
                    "pokemon": auction_data["pokemon"],
                    "current_bid": auction_data["current_bid"],
                    "bidder": auction_data.get("bidder"),
                    "end_time": end_time,
                    "channel_id": auction_data.get("channel_id"),
                }
            except Exception:
                continue
        return auctions

    def _normalize_guild_key(self, key):
        try:
            return int(key)
        except Exception:
            return str(key)

    def _ensure_guild(self, guild_id):
        gid = self._normalize_guild_key(guild_id)
        if gid not in self.users_data:
            self.users_data[gid] = {}
        if gid not in self.caught_pokemon:
            self.caught_pokemon[gid] = {}
        if gid not in self.spawn_channels:
            self.spawn_channels[gid] = []
        if gid not in self.market_listings:
            self.market_listings[gid] = {}
        if gid not in self.auctions:
            self.auctions[gid] = {}
        if gid not in self.trade_requests:
            self.trade_requests[gid] = {}
        if gid not in self.pending_battles:
            self.pending_battles[gid] = {}
        if gid not in self.activity_counts:
            self.activity_counts[gid] = 0
        if gid not in self.last_spawn_times:
            self.last_spawn_times[gid] = None
        return gid

    def _add_xp(self, pokemon, amount):
        if "level" not in pokemon or not isinstance(pokemon.get("level"), int):
            pokemon["level"] = 1
        if "xp" not in pokemon or not isinstance(pokemon.get("xp"), int):
            pokemon["xp"] = 0
        if pokemon["level"] >= 100:
            return False
        old_max_hp = None
        if isinstance(pokemon.get("current_hp"), int):
            old_max_hp = self._battle_stats(pokemon).get("hp", 0)

        pokemon["xp"] += int(amount * self.xp_multiplier * max(0.0, self.event_xp_multiplier))
        leveled = False
        while pokemon["xp"] >= pokemon["level"] * 100 and pokemon["level"] < 100:
            pokemon["xp"] -= pokemon["level"] * 100
            pokemon["level"] += 1
            leveled = True
            self._handle_evolution(pokemon)
        if old_max_hp is not None:
            new_max_hp = self._battle_stats(pokemon).get("hp", 0)
            cur_hp = pokemon.get("current_hp", new_max_hp)
            if not isinstance(cur_hp, int):
                cur_hp = new_max_hp
            delta = max(0, new_max_hp - old_max_hp)
            pokemon["current_hp"] = min(new_max_hp, max(0, cur_hp + delta))
        return leveled

    def _handle_evolution(self, pokemon):
        try:
            if not self.enable_evolution:
                return
            current = pokemon.get("name")
            if not current:
                return
            evo = self.evolutions.get(current)
            if not evo:
                return
            if pokemon.get("level", 1) < evo.get("level", 999):
                return
            target = evo.get("evolves_to")
            if not target:
                return
            # Block Gmax/Mega evolutions unless explicitly caught
            if "gmax" in target.lower() or "mega" in target.lower():
                return
            # Ensure target exists in sprite list
            if target not in self.pokemon_list and target not in self.limited_edition_pokemon:
                return
            pokemon["name"] = target
            # reset xp overflow handled already; keep IVs/level
        except Exception:
            pass

    def generate_ivs(self):
        return {
            "HP": random.randint(self.iv_min, self.iv_max),
            "Attack": random.randint(self.iv_min, self.iv_max),
            "Defense": random.randint(self.iv_min, self.iv_max),
            "Special Attack": random.randint(self.iv_min, self.iv_max),
            "Special Defense": random.randint(self.iv_min, self.iv_max),
            "Speed": random.randint(self.iv_min, self.iv_max)
        }

    def _ensure_user_data(self, guild_id, user_id):
        gid = self._ensure_guild(guild_id)
        created = False
        if user_id not in self.users_data[gid]:
            self.users_data[gid][user_id] = {
                "currency": self.starting_balance,
                "trades": 0,
                "selected_id": None,
            }
            created = True
        if user_id not in self.caught_pokemon[gid]:
            self.caught_pokemon[gid][user_id] = []
            created = True
        user_data = self.users_data[gid][user_id]
        if "currency" not in user_data or not isinstance(user_data.get("currency"), int):
            try:
                user_data["currency"] = int(user_data.get("currency", self.starting_balance))
            except Exception:
                user_data["currency"] = self.starting_balance
            created = True
        if "trades" not in user_data or not isinstance(user_data.get("trades"), int):
            try:
                user_data["trades"] = int(user_data.get("trades", 0))
            except Exception:
                user_data["trades"] = 0
            created = True
        if "selected_id" not in user_data:
            user_data["selected_id"] = None
            created = True
        if "inventory" not in user_data or not isinstance(user_data.get("inventory"), dict):
            user_data["inventory"] = {}
            created = True
        if "stats" not in user_data or not isinstance(user_data.get("stats"), dict):
            user_data["stats"] = {
                "caught": 0,
                "shinies": 0,
                "battles_won": 0,
                "battles_lost": 0,
                "battles_played": 0,
                "messages": 0,
            }
            created = True
        if "achievements" not in user_data or not isinstance(user_data.get("achievements"), list):
            user_data["achievements"] = []
            created = True
        if "quests" not in user_data or not isinstance(user_data.get("quests"), dict):
            user_data["quests"] = {}
            created = True
        self._ensure_quests(user_data)
        if created:
            self._save_data()
        return self.users_data[gid][user_id]

    def _get_pokemon_by_id(self, guild_id, user_id, pokemon_id):
        gid = self._ensure_guild(guild_id)
        if user_id not in self.caught_pokemon[gid]:
            return None
        pokemon_id = pokemon_id.strip().lower()
        for pokemon in self.caught_pokemon[gid][user_id]:
            if pokemon["id"].lower().startswith(pokemon_id) or pokemon["id"].lower() == pokemon_id:
                return pokemon
        return None

    def _remove_pokemon_by_id(self, guild_id, user_id, pokemon_id):
        gid = self._ensure_guild(guild_id)
        if user_id not in self.caught_pokemon[gid]:
            return False
        pokemon_id = pokemon_id.strip().lower()
        for i, pokemon in enumerate(self.caught_pokemon[gid][user_id]):
            if pokemon["id"].lower().startswith(pokemon_id) or pokemon["id"].lower() == pokemon_id:
                self.caught_pokemon[gid][user_id].pop(i)
                self._save_data()
                return True
        return False

    def _normalize_name(self, name):
        if not name:
            return ""
        return re.sub(r"[^a-z0-9]", "", name.lower())

    def _get_active_spawn_for_channel(self, channel_id):
        latest = None
        for message_id, data in self.active_pokemon.items():
            if not isinstance(data, dict):
                continue
            if data.get("channel_id") != channel_id:
                continue
            if latest is None:
                latest = (message_id, data)
                continue
            prev_ts = latest[1].get("spawned_at")
            cur_ts = data.get("spawned_at")
            if cur_ts and (prev_ts is None or cur_ts > prev_ts):
                latest = (message_id, data)
        return latest

    def _format_pokemon_label(self, pokemon, selected_id=None):
        name = pokemon.get("name", "Unknown")
        nickname = pokemon.get("nickname")
        if nickname:
            name = f"{nickname} ({name})"
        if pokemon.get("favorite"):
            name = f"[F] {name}"
        if selected_id and pokemon.get("id") == selected_id:
            name = f"[S] {name}"
        return name

    def _ensure_quests(self, user_data):
        if not self.enable_quests:
            return
        quests = user_data.setdefault("quests", {})

        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        week = now.isocalendar()
        week_key = f"{week[0]}-W{week[1]}"

        daily = quests.get("daily", {})
        if daily.get("date") != today:
            quests["daily"] = self._roll_daily_quest(today)

        weekly = quests.get("weekly", {})
        if weekly.get("week") != week_key:
            quests["weekly"] = self._roll_weekly_quest(week_key)

    def _roll_daily_quest(self, date_key):
        catch_target = random.randint(2, 6)
        message_target = random.randint(10, 30)
        reward = random.randint(50, 120)
        return {
            "date": date_key,
            "tasks": {"catch": catch_target, "message": message_target},
            "progress": {"catch": 0, "message": 0},
            "reward": reward,
            "claimed": False,
        }

    def _roll_weekly_quest(self, week_key):
        catch_target = random.randint(20, 40)
        message_target = random.randint(80, 160)
        reward = random.randint(300, 600)
        return {
            "week": week_key,
            "tasks": {"catch": catch_target, "message": message_target},
            "progress": {"catch": 0, "message": 0},
            "reward": reward,
            "claimed": False,
        }

    def _quest_complete(self, quest):
        tasks = quest.get("tasks", {})
        progress = quest.get("progress", {})
        for key, target in tasks.items():
            if progress.get(key, 0) < target:
                return False
        return True

    def _increment_quest_progress(self, user_data, task_key, amount):
        if not self.enable_quests:
            return
        quests = user_data.get("quests", {})
        for period in ("daily", "weekly"):
            quest = quests.get(period)
            if not quest or quest.get("claimed"):
                continue
            tasks = quest.get("tasks", {})
            if task_key not in tasks:
                continue
            progress = quest.setdefault("progress", {})
            progress[task_key] = min(tasks[task_key], progress.get(task_key, 0) + amount)

    def _achievement_definitions(self):
        return [
            {"key": "caught_10", "name": "Collector I", "stat": "caught", "target": 10, "reward": 50},
            {"key": "caught_100", "name": "Collector II", "stat": "caught", "target": 100, "reward": 200},
            {"key": "caught_500", "name": "Collector III", "stat": "caught", "target": 500, "reward": 500},
            {"key": "shiny_1", "name": "First Shiny", "stat": "shinies", "target": 1, "reward": 200},
            {"key": "battles_5", "name": "Battler I", "stat": "battles_won", "target": 5, "reward": 100},
            {"key": "battles_25", "name": "Battler II", "stat": "battles_won", "target": 25, "reward": 300},
        ]

    def _update_achievements(self, user_data):
        unlocked = []
        achievements = user_data.setdefault("achievements", [])
        stats = user_data.get("stats", {})
        for definition in self._achievement_definitions():
            if definition["key"] in achievements:
                continue
            if stats.get(definition["stat"], 0) >= definition["target"]:
                achievements.append(definition["key"])
                user_data["currency"] += definition.get("reward", 0)
                unlocked.append(definition)
        return unlocked

    def _record_catch(self, user_data, is_shiny=False):
        stats = user_data.setdefault("stats", {})
        stats["caught"] = stats.get("caught", 0) + 1
        if is_shiny:
            stats["shinies"] = stats.get("shinies", 0) + 1
        self._increment_quest_progress(user_data, "catch", 1)
        return self._update_achievements(user_data)

    def _get_inventory(self, user_data):
        if "inventory" not in user_data or not isinstance(user_data.get("inventory"), dict):
            user_data["inventory"] = {}
        return user_data["inventory"]

    def _get_selected_or_first(self, guild_id, user_id):
        user_data = self._ensure_user_data(guild_id, user_id)
        selected_id = user_data.get("selected_id")
        if selected_id:
            pokemon = self._get_pokemon_by_id(guild_id, user_id, selected_id)
            if pokemon is not None:
                return pokemon
        if self.caught_pokemon.get(guild_id, {}).get(user_id):
            pokemon = self.caught_pokemon[guild_id][user_id][0]
            user_data["selected_id"] = pokemon["id"]
            self._save_data()
            return pokemon
        return None

    def _battle_stats(self, pokemon):
        level = pokemon.get("level", 1)
        ivs = pokemon.get("ivs", {})
        return {
            "hp": 50 + level * 2 + ivs.get("HP", 0),
            "atk": 10 + level + ivs.get("Attack", 0),
            "defn": 10 + level + ivs.get("Defense", 0),
            "spd": 10 + level + ivs.get("Speed", 0),
        }

    def _simulate_battle(self, pokemon_a, pokemon_b):
        stats_a = self._battle_stats(pokemon_a)
        stats_b = self._battle_stats(pokemon_b)

        hp_a = stats_a["hp"]
        hp_b = stats_b["hp"]

        name_a = pokemon_a.get("name", "Pokemon A")
        name_b = pokemon_b.get("name", "Pokemon B")

        order = [(pokemon_a, stats_a, "A"), (pokemon_b, stats_b, "B")]
        if stats_b["spd"] > stats_a["spd"]:
            order = [(pokemon_b, stats_b, "B"), (pokemon_a, stats_a, "A")]
        elif stats_b["spd"] == stats_a["spd"]:
            if random.random() < 0.5:
                order = [(pokemon_b, stats_b, "B"), (pokemon_a, stats_a, "A")]

        log = []
        turn = 1
        while hp_a > 0 and hp_b > 0 and turn <= 50:
            for mon, stats, tag in order:
                if hp_a <= 0 or hp_b <= 0:
                    break
                if tag == "A":
                    damage = max(1, stats["atk"] - stats_b["defn"] // 2 + random.randint(-2, 2))
                    hp_b -= damage
                    log.append(f"Turn {turn}: {name_a} hit for {damage} (HP {max(hp_b,0)})")
                else:
                    damage = max(1, stats["atk"] - stats_a["defn"] // 2 + random.randint(-2, 2))
                    hp_a -= damage
                    log.append(f"Turn {turn}: {name_b} hit for {damage} (HP {max(hp_a,0)})")
                turn += 1
                if len(log) >= 8:
                    break
            if len(log) >= 8:
                break

        winner = "A" if hp_a > hp_b else "B"
        return winner, log, hp_a, hp_b

    def _award_message_xp(self, guild_id, user_id):
        key = (guild_id, user_id)
        now = datetime.now()
        last = self.last_xp_times.get(key)
        if last and (now - last).total_seconds() < 60:
            return

        user_data = self._ensure_user_data(guild_id, user_id)
        selected_id = user_data.get("selected_id")
        if not selected_id:
            return

        pokemon = self._get_pokemon_by_id(guild_id, user_id, selected_id)
        if pokemon is None:
            return
        if pokemon.get("level", 1) >= 100:
            return

        gained = random.randint(5, 15)
        self._add_xp(pokemon, gained)
        self.last_xp_times[key] = now
        stats = user_data.setdefault("stats", {})
        stats["messages"] = stats.get("messages", 0) + 1
        self._increment_quest_progress(user_data, "message", 1)
        self._update_achievements(user_data)
        self._save_data()

    async def spawn_pokemon(self, preferred_guild_id=None, force_channel_id=None, ignore_window=False, ignore_max=False):
        all_channels = []
        removed = False
        for gid, channels in list(self.spawn_channels.items()):
            for cid in list(channels):
                ch = self.get_channel(cid)
                if ch and ch.permissions_for(ch.guild.me).send_messages:
                    if preferred_guild_id is None or gid == preferred_guild_id:
                        all_channels.append((gid, cid, ch))
                else:
                    try:
                        self.spawn_channels[gid].remove(cid)
                        removed = True
                        print(f"Missing access to channel {cid}; removing from spawn list.")
                    except ValueError:
                        pass

        if removed:
            self._save_data()

        # If a force_channel_id is provided, use it directly (bypasses spawn list filtering)
        channel = None
        guild_id = None
        channel_id = None
        if force_channel_id is not None:
            channel = self.get_channel(force_channel_id)
            if channel and channel.permissions_for(channel.guild.me).send_messages:
                guild_id = channel.guild.id
                channel_id = channel.id
            else:
                print(f"Force channel {force_channel_id} not accessible; falling back to spawn list.")
                channel = None

        if channel is None:
            if not all_channels:
                print("No spawn channels configured. Use /addchannel to add one.")
                return
            guild_id, channel_id, channel = random.choice(all_channels)

        # Spawn window check
        now = datetime.now()
        hour = now.hour
        if not ignore_window and not (self.spawn_window_start <= hour < self.spawn_window_end):
            return

        # Max concurrent spawns (global count)
        if not ignore_max and self.max_concurrent_spawns and len(self.active_pokemon) >= self.max_concurrent_spawns:
            return

        if channel is None:
            print(f"Failed to retrieve channel ID {channel_id}. Removing from spawn list.")
            if guild_id in self.spawn_channels and channel_id in self.spawn_channels[guild_id]:
                self.spawn_channels[guild_id].remove(channel_id)
                self._save_data()
            return

        pokemon, sprite_url, shiny_sprite_url = self._pick_random_pokemon()
        if not pokemon or not sprite_url:
            print("No available Pokémon to spawn.")
            return

        is_shiny = random.randint(1, max(1, self.shiny_odds)) == 1
        display_sprite = shiny_sprite_url if is_shiny else sprite_url

        embed = discord.Embed(
            title=f"A wild {'✨ ' if is_shiny else ''}{pokemon} appeared!",
            description="Click the button below to catch it!",
            color=0x00ff00
        )
        embed.set_image(url=display_sprite)

        view = CatchButton(self, pokemon, is_shiny)
        try:
            message = await channel.send(embed=embed, view=view)
        except discord.Forbidden:
            print(f"Missing access to channel {channel_id}; removing from spawn list.")
            if guild_id in self.spawn_channels and channel_id in self.spawn_channels[guild_id]:
                self.spawn_channels[guild_id].remove(channel_id)
                self._save_data()
            return
        view.message = message
        self.active_pokemon[message.id] = {
            "name": pokemon,
            "channel_id": channel_id,
            "guild_id": guild_id,
            "is_shiny": is_shiny,
            "spawned_at": datetime.now(),
        }
        self.last_spawn_times[guild_id] = datetime.now()
        self.activity_counts[guild_id] = 0

    def _get_pokemon_weight(self, name):
        r = self.rarity.get(name, 100)
        return max(1, int(100000 / max(1, r)))

    def _sanitize_data(self):
        # Ensure all core containers are dicts
        for attr in [
            "users_data",
            "caught_pokemon",
            "spawn_channels",
            "market_listings",
            "trade_requests",
            "auctions",
            "pending_battles",
            "active_pokemon",
            "activity_counts",
            "last_spawn_times",
            "last_xp_times",
        ]:
            val = getattr(self, attr, {})
            if not isinstance(val, dict):
                setattr(self, attr, {})

        # Ensure numeric counters are ints
        for attr in ["next_pokemon_id", "next_listing_id", "next_auction_id"]:
            try:
                setattr(self, attr, int(getattr(self, attr, 1)))
            except Exception:
                setattr(self, attr, 1)

    async def sync_all_commands(self):
        """Sync slash commands globally, with a per-guild fallback to surface bad data."""
        try:
            synced = await self.tree.sync()
            print(f"\nSynced {len(synced)} global slash commands")
            return synced
        except Exception as e:
            print(f"\nGlobal sync failed: {e}")
            traceback.print_exc()

        results = []
        for guild in self.guilds:
            try:
                guild_synced = await self.tree.sync(guild=guild)
                results.extend(guild_synced)
                print(f"  • Synced {len(guild_synced)} commands for {guild.name} ({guild.id})")
            except Exception as e:
                print(f"  • Failed to sync commands for guild {guild.id}: {e}")
                traceback.print_exc()
        return results

    def _get_sprite_urls(self, name):
        normal = self.pokemon_list.get(name)
        shiny = self.pokemon_shiny.get(name, normal)
        if name in self.limited_edition_pokemon:
            normal = self.limited_edition_pokemon[name].get("sprite_url") or normal
            shiny = normal if not shiny else shiny
        return normal, shiny

    def _pick_random_pokemon(self):
        available = []
        for name, url in self.pokemon_list.items():
            shiny_url = self.pokemon_shiny.get(name, url)
            available.append((name, url, shiny_url))

        if self.enable_limited_spawns:
            for name, data in self.limited_edition_pokemon.items():
                if datetime.now() <= data["expiration_date"] and data.get("sprite_url"):
                    url = data["sprite_url"]
                    available.append((name, url, url))
        if not available:
            return None, None, None

        weights = [self._get_pokemon_weight(name) for name, _, _ in available]
        total = sum(weights)
        choice_point = random.randint(1, total)
        cumulative = 0
        for (name, url, shiny_url), w in zip(available, weights):
            cumulative += w
            if choice_point <= cumulative:
                return name, url, shiny_url
        return available[-1]


bot = PokemonBot()


@tasks.loop(minutes=30)
async def random_spawn():
    await bot.spawn_pokemon()


@random_spawn.before_loop
async def before_random_spawn():
    random_spawn.change_interval(minutes=bot.spawn_interval_minutes)
    await bot.wait_until_ready()


# ============ SLASH COMMANDS ============

@bot.tree.command(name="catch", description="Catch a wild Pokemon (type the name, or use the button)")
@app_commands.describe(pokemon_name="Name of the Pokemon to catch")
async def catch_command(interaction: discord.Interaction, pokemon_name: Optional[str] = None):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    if pokemon_name is None:
        await interaction.response.send_message(
            "To catch Pokemon, click the **Catch!** button or use `/catch <name>`.",
            ephemeral=True
        )
        return
    if interaction.channel is None:
        await interaction.response.send_message("This command must be used in a channel.", ephemeral=True)
        return

    active = bot._get_active_spawn_for_channel(interaction.channel.id)
    if not active:
        await interaction.response.send_message("There is no wild Pokemon to catch right now.", ephemeral=True)
        return
    message_id, spawn = active
    actual_name = spawn.get("name")
    if bot._normalize_name(pokemon_name) != bot._normalize_name(actual_name):
        await interaction.response.send_message("That guess is incorrect.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    ivs = bot.generate_ivs()
    pokemon_id = bot._generate_pokemon_id()
    level = random.randint(bot.catch_level_min, bot.catch_level_max)
    is_shiny = bool(spawn.get("is_shiny"))
    max_hp = bot._battle_stats({"level": level, "ivs": ivs}).get("hp", 0)

    bot.caught_pokemon[gid][interaction.user.id].append({
        "id": pokemon_id,
        "name": actual_name,
        "ivs": ivs,
        "level": level,
        "xp": 0,
        "shiny": is_shiny,
        "current_hp": max_hp,
        "nickname": None,
        "favorite": False,
    })
    if user_data.get("selected_id") is None:
        user_data["selected_id"] = pokemon_id
    unlocked = bot._record_catch(user_data, is_shiny)
    bot._save_data()
    bot.active_pokemon.pop(message_id, None)

    # Best-effort: remove button from the spawn message
    try:
        channel = bot.get_channel(interaction.channel.id)
        if channel is not None:
            message = await channel.fetch_message(message_id)
            if message is not None:
                await message.edit(view=None)
    except Exception:
        pass

    iv_total = sum(ivs.values())
    achievement_text = ""
    if unlocked:
        names = ", ".join(a["name"] for a in unlocked)
        achievement_text = f"\nAchievements unlocked: {names}"
    shiny_text = "Shiny " if is_shiny else ""
    await interaction.response.send_message(
        f"{interaction.user.mention} caught {shiny_text}**{actual_name}**!\n"
        f"Level: {level} | IV Total: {iv_total}/186 | ID: `{pokemon_id}`{achievement_text}"
    )


@bot.tree.command(name="hint", description="Get a hint for the wild Pokemon")
async def hint(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    if interaction.channel is None:
        await interaction.response.send_message("This command must be used in a channel.", ephemeral=True)
        return

    active = bot._get_active_spawn_for_channel(interaction.channel.id)
    if not active:
        await interaction.response.send_message("There is no wild Pokemon to hint right now.", ephemeral=True)
        return
    _, spawn = active
    name = spawn.get("name", "")
    letters = [i for i, c in enumerate(name) if c.isalpha()]
    if not letters:
        await interaction.response.send_message("Hint unavailable.", ephemeral=True)
        return
    blanks = set(random.sample(letters, max(1, len(letters) // 2)))
    hint_text = "".join("_" if i in blanks else c for i, c in enumerate(name))
    await interaction.response.send_message(f"Hint: `{hint_text}`")


@bot.tree.command(name="balance", description="Check your PokéCoin balance")
async def balance(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    await interaction.response.send_message(
        f"{interaction.user.mention}, you have **{user_data['currency']}** PokéCoins!"
    )


@bot.tree.command(name="daily", description="Collect your daily PokéCoins")
async def daily(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    daily_reward = random.randint(bot.daily_min, bot.daily_max)
    user_data["currency"] += daily_reward
    xp_message = ""
    if interaction.user.id in bot.caught_pokemon[gid] and bot.caught_pokemon[gid][interaction.user.id]:
        pokemon = random.choice(bot.caught_pokemon[gid][interaction.user.id])
        leveled = bot._add_xp(pokemon, random.randint(20, 50))
        xp_message = f"\n🎯 **{pokemon['name']}** gained XP{' and leveled up!' if leveled else '!'}"
    bot._save_data()
    await interaction.response.send_message(
        f"{interaction.user.mention} collected their daily reward of **{daily_reward}** PokéCoins! "
        f"New balance: **{user_data['currency']}**{xp_message}"
    )


@bot.tree.command(name="pokedex", description="View your Pokémon collection")
async def pokedex(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    selected_id = user_data.get("selected_id")
    if interaction.user.id in bot.caught_pokemon[gid] and bot.caught_pokemon[gid][interaction.user.id]:
        embed = discord.Embed(title=f"{interaction.user.display_name}'s Pokédex", color=0x7289DA)
        for pokemon in bot.caught_pokemon[gid][interaction.user.id][:15]:
            iv_total = sum(pokemon["ivs"].values())
            embed.add_field(
                name=f"{bot._format_pokemon_label(pokemon, selected_id)} (ID: {pokemon['id']})",
                value=f"Lvl {pokemon.get('level', 1)} | IV Total: {iv_total}/186",
                inline=True
            )
        if len(bot.caught_pokemon[gid][interaction.user.id]) > 15:
            embed.set_footer(text=f"Showing 15 of {len(bot.caught_pokemon[gid][interaction.user.id])} Pokémon")
        await interaction.response.send_message(embed=embed)
    else:
        await interaction.response.send_message(f"{interaction.user.mention} hasn't caught any Pokémon yet!")


@bot.tree.command(name="pokemoninfo", description="Check a Pokémon's stats")
@app_commands.describe(pokemon_id="The ID number of the Pokémon to check")
async def pokemoninfo(interaction: discord.Interaction, pokemon_id: str):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
    if pokemon is None:
        await interaction.response.send_message(
            "Pokémon not found! Make sure you have the correct ID.",
            ephemeral=True
        )
        return
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    selected_id = user_data.get("selected_id")
    display_name = bot._format_pokemon_label(pokemon, selected_id)

    ivs = pokemon["ivs"]
    iv_total = sum(ivs.values())
    embed = discord.Embed(title=f"{display_name} Info", color=0x00ff00)
    shiny_flag = " (Shiny)" if pokemon.get("shiny") else ""
    embed.add_field(name="ID", value=pokemon["id"], inline=False)
    embed.add_field(name="Form", value=f"{pokemon['name']}{shiny_flag}", inline=False)
    if pokemon.get("nickname"):
        embed.add_field(name="Nickname", value=pokemon.get("nickname"), inline=True)
    embed.add_field(name="Favorite", value="Yes" if pokemon.get("favorite") else "No", inline=True)
    embed.add_field(name="Level", value=str(pokemon.get("level", 1)), inline=True)
    embed.add_field(
        name="XP",
        value=f"{pokemon.get('xp', 0)}/{max(1, pokemon.get('level', 1) * 100)}",
        inline=True
    )
    normal_url, shiny_url = bot._get_sprite_urls(pokemon["name"])
    if normal_url:
        embed.set_thumbnail(url=normal_url)
    if shiny_url:
        embed.set_image(url=shiny_url)
    embed.add_field(
        name="IVs",
        value=f"**HP**: {ivs['HP']}\n**Attack**: {ivs['Attack']}\n**Defense**: {ivs['Defense']}\n"
              f"**Sp. Atk**: {ivs['Special Attack']}\n**Sp. Def**: {ivs['Special Defense']}\n**Speed**: {ivs['Speed']}",
        inline=True
    )
    embed.add_field(name="Stats", value=f"**Total IV**: {iv_total}/186", inline=True)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="release", description="Release a Pokémon from your collection")
@app_commands.describe(pokemon_id="The ID of the Pokémon to release")
async def release(interaction: discord.Interaction, pokemon_id: str):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
    if pokemon is None:
        await interaction.response.send_message(
            "Pokémon not found! Make sure you have the correct ID.",
            ephemeral=True
        )
        return
    removed_id = pokemon["id"]
    if bot._remove_pokemon_by_id(gid, interaction.user.id, pokemon_id):
        user_data = bot._ensure_user_data(gid, interaction.user.id)
        if user_data.get("selected_id") == removed_id:
            remaining = bot.caught_pokemon[gid].get(interaction.user.id, [])
            user_data["selected_id"] = remaining[0]["id"] if remaining else None
        bot._save_data()
        await interaction.response.send_message("✅ Pokémon released!")
    else:
        await interaction.response.send_message(
            "Pokémon not found! Make sure you have the correct ID.",
            ephemeral=True
        )


@bot.tree.command(name="select", description="Select a Pokemon to gain XP from chatting")
@app_commands.describe(pokemon_id="The ID of the Pokemon to select")
async def select(interaction: discord.Interaction, pokemon_id: str):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
    if pokemon is None:
        await interaction.response.send_message("Pokemon not found! Make sure you have the correct ID.", ephemeral=True)
        return
    user_data["selected_id"] = pokemon["id"]
    bot._save_data()
    await interaction.response.send_message(f"Selected **{bot._format_pokemon_label(pokemon)}** (ID: `{pokemon['id']}`) as your active Pokemon.")


@bot.tree.command(name="nickname", description="Set or reset a Pokemon nickname")
@app_commands.describe(pokemon_id="The ID of the Pokemon to nickname", nickname="New nickname or 'reset'")
async def nickname(interaction: discord.Interaction, pokemon_id: str, nickname: Optional[str] = None):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
    if pokemon is None:
        await interaction.response.send_message("Pokemon not found! Make sure you have the correct ID.", ephemeral=True)
        return
    if nickname is None:
        current = pokemon.get("nickname") or "(none)"
        await interaction.response.send_message(f"Current nickname: {current}")
        return
    if nickname.lower() == "reset":
        pokemon["nickname"] = None
    else:
        if len(nickname) > 50:
            await interaction.response.send_message("Nickname too long (max 50 chars).", ephemeral=True)
            return
        pokemon["nickname"] = nickname
    bot._save_data()
    await interaction.response.send_message(f"Nickname updated for **{pokemon['name']}** (ID: `{pokemon['id']}`).")


@bot.tree.command(name="favorite", description="Mark a Pokemon as favorite")
@app_commands.describe(pokemon_id="The ID of the Pokemon to favorite")
async def favorite(interaction: discord.Interaction, pokemon_id: str):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
    if pokemon is None:
        await interaction.response.send_message("Pokemon not found! Make sure you have the correct ID.", ephemeral=True)
        return
    pokemon["favorite"] = True
    bot._save_data()
    await interaction.response.send_message(f"Favorited **{bot._format_pokemon_label(pokemon)}** (ID: `{pokemon['id']}`).")


@bot.tree.command(name="unfavorite", description="Unfavorite a Pokemon")
@app_commands.describe(pokemon_id="The ID of the Pokemon to unfavorite")
async def unfavorite(interaction: discord.Interaction, pokemon_id: str):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
    if pokemon is None:
        await interaction.response.send_message("Pokemon not found! Make sure you have the correct ID.", ephemeral=True)
        return
    pokemon["favorite"] = False
    bot._save_data()
    await interaction.response.send_message(f"Unfavorited **{bot._format_pokemon_label(pokemon)}** (ID: `{pokemon['id']}`).")


@bot.tree.command(name="releaseall", description="Release multiple Pokemon at once")
@app_commands.describe(confirm="Set true to confirm release", include_favorites="Also release favorites", include_selected="Also release selected")
async def releaseall(interaction: discord.Interaction, confirm: bool = False, include_favorites: bool = False, include_selected: bool = False):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    if not confirm:
        await interaction.response.send_message("Add `confirm: true` to release Pokemon.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    selected_id = user_data.get("selected_id")
    pokemon_list = list(bot.caught_pokemon[gid].get(interaction.user.id, []))
    if not pokemon_list:
        await interaction.response.send_message("You have no Pokemon to release.", ephemeral=True)
        return
    kept = []
    released = []
    for mon in pokemon_list:
        if not include_favorites and mon.get("favorite"):
            kept.append(mon)
            continue
        if not include_selected and selected_id and mon.get("id") == selected_id:
            kept.append(mon)
            continue
        released.append(mon)
    if not released:
        await interaction.response.send_message("Nothing to release with the current settings.", ephemeral=True)
        return
    bot.caught_pokemon[gid][interaction.user.id] = kept
    if selected_id and all(mon.get("id") != selected_id for mon in kept):
        user_data["selected_id"] = kept[0]["id"] if kept else None
    bot._save_data()
    await interaction.response.send_message(f"Released **{len(released)}** Pokemon.")


@bot.tree.command(name="mypokemon", description="View your Pokémon collection with details")
async def mypokemon(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    selected_id = user_data.get("selected_id")
    if interaction.user.id in bot.caught_pokemon[gid] and bot.caught_pokemon[gid][interaction.user.id]:
        embed = discord.Embed(title=f"{interaction.user.display_name}'s Pokémon Collection", color=0x7289DA)
        for i, pokemon in enumerate(bot.caught_pokemon[gid][interaction.user.id][:10]):
            ivs = pokemon["ivs"]
            iv_total = sum(ivs.values())
            embed.add_field(
                name=f"{i + 1}. {bot._format_pokemon_label(pokemon, selected_id)} (ID: {pokemon['id']})",
                value=f"Lvl {pokemon.get('level', 1)} | IV Total: {iv_total}/186",
                inline=True
            )
        if len(bot.caught_pokemon[gid][interaction.user.id]) > 10:
            embed.set_footer(
                text=f"Showing 10 of {len(bot.caught_pokemon[gid][interaction.user.id])} Pokémon. Use /pokemoninfo for details."
            )
        await interaction.response.send_message(embed=embed)
    else:
        await interaction.response.send_message(f"{interaction.user.mention} hasn't caught any Pokémon yet!")


@bot.tree.command(name="help", description="Show all available commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(title="Pokemon Bot Commands", color=0x00ff00)
    embed.add_field(
        name="Game Commands",
        value="- Click **Catch!** button - Catch spawned Pokemon\n"
              "- `/catch <name>` - Catch a spawn by name\n"
              "- `/hint` - Reveal a hint for the spawn\n"
              "- `/pokedex` - View your Pokemon with IDs\n"
              "- `/pokemoninfo <id>` - Check Pokemon stats\n"
              "- `/release <id>` - Release a Pokemon\n"
              "- `/releaseall` - Release multiple Pokemon (confirm)\n"
              "- `/select <id>` - Select active Pokemon\n"
              "- `/nickname <id> <name/reset>` - Set nickname\n"
              "- `/favorite <id>` - Favorite a Pokemon\n"
              "- `/unfavorite <id>` - Unfavorite a Pokemon\n"
              "- `/mypokemon` - View your collection\n"
              "- `/train <id>` - Spend coins for XP",
        inline=False
    )
    embed.add_field(
        name="Economy",
        value="- `/balance` - Check your balance\n"
              "- `/daily` - Collect daily reward\n"
              "- `/shop` - View shop items\n"
              "- `/buy <item> <quantity>` - Buy an item\n"
              "- `/inventory` - View your items\n"
              "- `/use <item> [pokemon_id]` - Use an item\n"
              "- `/heal [id|all]` - Heal Pokemon for coins\n"
              "- `/market list` - View market\n"
              "- `/market sell <id> <price>` - Sell Pokemon\n"
              "- `/market buy <listing_id>` - Buy Pokemon\n"
              "- `/givecurrency <user> <amount>` - Give currency (admin)\n"
              "- `/addcoins <user> <amount>` - Add coins (admin)",
        inline=False
    )
    embed.add_field(
        name="Auctions",
        value="- `/auction list` - View auctions\n"
              "- `/auction create <id> <starting_bid>` - Create auction\n"
              "- `/auction bid <auction_id> <amount>` - Place bid",
        inline=False
    )
    embed.add_field(
        name="Trading",
        value="- `/trade <user> <pokemon_id>` - Send trade request\n"
              "- `/accepttrade <user> <pokemon_id>` - Accept trade\n"
              "- `/canceltrade` - Cancel a pending trade",
        inline=False
    )
    embed.add_field(
        name="Battles",
        value="- `/battle <user> [pokemon_id]` - Challenge a user\n"
              "- `/acceptbattle <user>` - Accept a battle\n"
              "- `/declinebattle [user]` - Decline a battle",
        inline=False
    )
    embed.add_field(
        name="Progress",
        value="- `/quests` - View daily/weekly quests\n"
              "- `/claimquests [period]` - Claim quest rewards\n"
              "- `/achievements` - View achievements\n"
              "- `/event` - View current event",
        inline=False
    )
    embed.add_field(
        name="Admin Commands",
        value="- `/addchannel` - Add spawn channel\n"
              "- `/removechannel` - Remove spawn channel\n"
              "- `/spawnchannels` - List spawn channels\n"
              "- `/forcespawn` - Force a Pokemon spawn\n"
              "- `/removeallpokemons <user>` - Remove all Pokemon\n"
              "- `/settings` - View/update spawn settings\n"
              "- `/economysettings` - View/update economy settings\n"
              "- `/marketsettings` - View/update market settings\n"
              "- `/battlesettings` - Update battle settings\n"
              "- `/questsettings` - Update quest settings\n"
              "- `/setevent` - Set current event\n"
              "- `/synccommands` - Sync slash commands\n"
              "- `/listchannels` - List text channels",
        inline=False
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="shop", description="View items for sale")
async def shop(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    items = []
    for item, data in bot.shop_items.items():
        items.append(f"- {item}: {data['price']} coins - {data['description']}")
    if not items:
        await interaction.response.send_message("No items available.")
        return
    await interaction.response.send_message("Shop items:\n" + "\n".join(items))


@bot.tree.command(name="inventory", description="View your items")
async def inventory(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    inv = bot._get_inventory(user_data)
    if not inv:
        await interaction.response.send_message("Your inventory is empty.")
        return
    lines_out = [f"- {k}: {v}" for k, v in inv.items() if v > 0]
    if not lines_out:
        await interaction.response.send_message("Your inventory is empty.")
        return
    await interaction.response.send_message("Inventory:\n" + "\n".join(lines_out))


@bot.tree.command(name="buy", description="Buy an item from the shop")
@app_commands.describe(item="Item name", quantity="How many to buy")
async def buy(interaction: discord.Interaction, item: str, quantity: int = 1):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    if quantity < 1:
        await interaction.response.send_message("Quantity must be at least 1.", ephemeral=True)
        return
    item_key = item.lower()
    if item_key not in bot.shop_items:
        await interaction.response.send_message("Item not found. Use /shop to see items.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    price = bot.shop_items[item_key]["price"]
    total_cost = price * quantity
    if user_data["currency"] < total_cost:
        await interaction.response.send_message("You do not have enough coins.", ephemeral=True)
        return
    user_data["currency"] -= total_cost
    inv = bot._get_inventory(user_data)
    inv[item_key] = inv.get(item_key, 0) + quantity
    bot._save_data()
    await interaction.response.send_message(f"Purchased {quantity}x {item_key} for {total_cost} coins.")


@bot.tree.command(name="use", description="Use an item from your inventory")
@app_commands.describe(item="Item name", pokemon_id="Pokemon ID (optional)")
async def use(interaction: discord.Interaction, item: str, pokemon_id: Optional[str] = None):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    inv = bot._get_inventory(user_data)
    item_key = item.lower()
    if inv.get(item_key, 0) < 1:
        await interaction.response.send_message("You do not have that item.", ephemeral=True)
        return
    if item_key in ("incense", "redeem"):
        await bot.spawn_pokemon(preferred_guild_id=gid, force_channel_id=interaction.channel.id, ignore_window=True, ignore_max=True)
        inv[item_key] -= 1
        if inv[item_key] <= 0:
            del inv[item_key]
        bot._save_data()
        await interaction.response.send_message(f"Used {item_key}. A Pokemon should appear soon.")
        return
    if item_key == "rare_candy":
        if pokemon_id is None:
            selected = user_data.get("selected_id")
            pokemon_id = selected
        if not pokemon_id:
            await interaction.response.send_message("Select a Pokemon first or provide an ID.", ephemeral=True)
            return
        pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
        if pokemon is None:
            await interaction.response.send_message("Pokemon not found!", ephemeral=True)
            return
        if pokemon.get("level", 1) >= 100:
            await interaction.response.send_message("That Pokemon is already level 100.", ephemeral=True)
            return
        bot._add_xp(pokemon, 100)
        inv[item_key] -= 1
        if inv[item_key] <= 0:
            del inv[item_key]
        bot._save_data()
        await interaction.response.send_message(f"Used rare_candy on **{pokemon['name']}**.")
        return
    await interaction.response.send_message("Item cannot be used.", ephemeral=True)


# ============ MARKET COMMANDS ============

@bot.tree.command(name="market", description="Pokémon market system")
@app_commands.describe(
    action="Market action: list, sell, or buy",
    args="For sell: <pokemon_id> <price> | For buy: <listing_id>"
)
@app_commands.choices(action=[
    app_commands.Choice(name="list", value="list"),
    app_commands.Choice(name="sell", value="sell"),
    app_commands.Choice(name="buy", value="buy"),
])
async def market(interaction: discord.Interaction, action: app_commands.Choice[str], args: str = None):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)

    if action.value == "list":
        if not bot.market_listings.get(gid):
            await interaction.response.send_message("No Pokémon are currently listed for sale.")
            return
        embed = discord.Embed(title="Pokémon Market Listings", color=0x00ff00)
        for listing_id, listing in list(bot.market_listings[gid].items())[:10]:
            try:
                seller = await bot.fetch_user(listing["seller"])
                seller_name = seller.display_name
            except:
                seller_name = "Unknown"
            pokemon = listing["pokemon"]
            iv_total = sum(pokemon["ivs"].values())
            embed.add_field(
                name=f"Listing {listing_id[:8]} - {pokemon['name']}",
                value=f"Seller: {seller_name}\nPrice: {listing['price']} PokéCoins\nIV Total: {iv_total}/186",
                inline=False
            )
        await interaction.response.send_message(embed=embed)

    elif action.value == "sell":
        if args is None:
            await interaction.response.send_message(
                "Usage: `/market sell <pokemon_id> <price>`\nExample: `/market sell abc12345 500`",
                ephemeral=True
            )
            return
        try:
            args_list = args.split()
            pokemon_id = args_list[0]
            price = int(args_list[1])
        except:
            await interaction.response.send_message(
                "Usage: `/market sell <pokemon_id> <price>`\nExample: `/market sell abc12345 500`",
                ephemeral=True
            )
            return

        if price < 1:
            await interaction.response.send_message("Price must be at least 1 PokéCoin!", ephemeral=True)
            return

        pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
        if pokemon is None:
            await interaction.response.send_message("Pokémon not found! Make sure you have the correct ID.", ephemeral=True)
            return

        if len([l for l in bot.market_listings.get(gid, {}).values() if l.get("seller") == interaction.user.id]) >= bot.max_listings_per_user:
            await interaction.response.send_message(
                f"You have reached the max of {bot.max_listings_per_user} active listings.",
                ephemeral=True
            )
            return

        listing_id = bot._generate_listing_id()
        bot.market_listings.setdefault(gid, {})[listing_id] = {
            "seller": interaction.user.id,
            "pokemon": pokemon.copy(),
            "price": price
        }
        bot._remove_pokemon_by_id(gid, interaction.user.id, pokemon["id"])
        bot._save_data()
        await interaction.response.send_message(
            f"✅ Listed **{pokemon['name']}** for sale at **{price}** PokéCoins!\nListing ID: `{listing_id[:8]}`"
        )

    elif action.value == "buy":
        if args is None:
            await interaction.response.send_message("Usage: `/market buy <listing_id>`", ephemeral=True)
            return

        listing_id_input = args.strip().lower()
        found_listing_id = None
        for lid in bot.market_listings.get(gid, {}):
            if lid.lower().startswith(listing_id_input):
                found_listing_id = lid
                break

        if found_listing_id is None:
            await interaction.response.send_message("Listing not found!", ephemeral=True)
            return

        listing = bot.market_listings[gid][found_listing_id]

        if listing["seller"] == interaction.user.id:
            await interaction.response.send_message("You can't buy your own listing!", ephemeral=True)
            return

        buyer_data = bot._ensure_user_data(gid, interaction.user.id)
        if buyer_data["currency"] < listing["price"]:
            await interaction.response.send_message("You don't have enough PokéCoins!", ephemeral=True)
            return

        buyer_data["currency"] -= listing["price"]
        seller_data = bot._ensure_user_data(gid, listing["seller"])
        tax = int(listing["price"] * (bot.listing_tax_percent / 100))
        seller_data["currency"] += max(0, listing["price"] - tax)

        bot.caught_pokemon[gid][interaction.user.id].append(listing["pokemon"])
        del bot.market_listings[gid][found_listing_id]
        bot._save_data()

        try:
            seller_user = await bot.fetch_user(listing["seller"])
            seller_name = seller_user.display_name
        except:
            seller_name = "Unknown"

        await interaction.response.send_message(
            f"✅ {interaction.user.mention} purchased **{listing['pokemon']['name']}** from {seller_name} for **{listing['price']}** PokéCoins!"
        )


# ============ TRADING COMMANDS ============

@bot.tree.command(name="trade", description="Trade a Pokémon with another user")
@app_commands.describe(member="The user to trade with", pokemon_id="Your Pokémon's ID")
async def trade(interaction: discord.Interaction, member: discord.Member, pokemon_id: str):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)

    if member == interaction.user:
        await interaction.response.send_message("You can't trade with yourself!", ephemeral=True)
        return

    if member.bot:
        await interaction.response.send_message("You can't trade with bots!", ephemeral=True)
        return

    pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
    if pokemon is None:
        await interaction.response.send_message("Pokémon not found! Make sure you have the correct ID.", ephemeral=True)
        return

    bot.trade_requests.setdefault(gid, {})[interaction.user.id] = {
        "target": member.id,
        "pokemon_offered": pokemon,
        "pokemon_requested": None
    }
    bot._save_data()
    await interaction.response.send_message(
        f"📬 Trade request sent to {member.mention}!\n"
        f"You're offering: **{pokemon['name']}** (ID: {pokemon['id']})\n"
        f"{member.mention} can use `/accepttrade @{interaction.user.name} <their_pokemon_id>` to accept."
    )


@bot.tree.command(name="accepttrade", description="Accept a trade request")
@app_commands.describe(member="The user who sent the trade", pokemon_id="Your Pokémon's ID to trade")
async def accepttrade(interaction: discord.Interaction, member: discord.Member, pokemon_id: str):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)

    if member.id not in bot.trade_requests.get(gid, {}):
        await interaction.response.send_message("No trade request found from that user!", ephemeral=True)
        return

    trade_request = bot.trade_requests[gid][member.id]
    if trade_request["target"] != interaction.user.id:
        await interaction.response.send_message("That trade request isn't meant for you!", ephemeral=True)
        return

    pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
    if pokemon is None:
        await interaction.response.send_message("Pokémon not found! Make sure you have the correct ID.", ephemeral=True)
        return

    offered_pokemon = trade_request["pokemon_offered"]

    # Verify the offered pokemon still exists
    if bot._get_pokemon_by_id(gid, member.id, offered_pokemon["id"]) is None:
        del bot.trade_requests[gid][member.id]
        bot._save_data()
        await interaction.response.send_message("The offered Pokémon is no longer available!", ephemeral=True)
        return

    # Execute trade
    bot._remove_pokemon_by_id(gid, member.id, offered_pokemon["id"])
    bot._remove_pokemon_by_id(gid, interaction.user.id, pokemon["id"])

    bot._ensure_user_data(gid, member.id)
    bot._ensure_user_data(gid, interaction.user.id)

    bot.caught_pokemon[gid][interaction.user.id].append(offered_pokemon)
    bot.caught_pokemon[gid][member.id].append(pokemon)

    bot.users_data[gid][member.id]["trades"] += 1
    bot.users_data[gid][interaction.user.id]["trades"] += 1

    del bot.trade_requests[gid][member.id]
    bot._save_data()

    await interaction.response.send_message(
        f"✅ Trade completed!\n"
        f"{member.mention} received **{pokemon['name']}**\n"
        f"{interaction.user.mention} received **{offered_pokemon['name']}**"
    )


@bot.tree.command(name="canceltrade", description="Cancel your pending trade request")
async def canceltrade(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)

    if interaction.user.id in bot.trade_requests.get(gid, {}):
        del bot.trade_requests[gid][interaction.user.id]
        bot._save_data()
        await interaction.response.send_message("✅ Trade request cancelled!")
    else:
        await interaction.response.send_message("You don't have any pending trade requests.", ephemeral=True)


# ============ BATTLE COMMANDS ============

@bot.tree.command(name="battle", description="Challenge a user to a battle")
@app_commands.describe(member="Opponent", pokemon_id="Your Pokemon ID (optional)")
async def battle(interaction: discord.Interaction, member: discord.Member, pokemon_id: Optional[str] = None):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    if not bot.enable_battles:
        await interaction.response.send_message("Battles are currently disabled.", ephemeral=True)
        return
    if member.id == interaction.user.id:
        await interaction.response.send_message("You cannot battle yourself.", ephemeral=True)
        return
    if member.bot:
        await interaction.response.send_message("You cannot battle a bot.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id)
    pending = bot.pending_battles.setdefault(gid, {})

    if member.id in pending:
        await interaction.response.send_message("That user already has a pending battle request.", ephemeral=True)
        return
    for request in pending.values():
        if request.get("challenger_id") == interaction.user.id:
            await interaction.response.send_message("You already have a pending battle request.", ephemeral=True)
            return

    if pokemon_id:
        challenger_pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
    else:
        challenger_pokemon = bot._get_selected_or_first(gid, interaction.user.id)
    if challenger_pokemon is None:
        await interaction.response.send_message("You do not have any Pokemon to battle with.", ephemeral=True)
        return
    if not bot.caught_pokemon.get(gid, {}).get(member.id):
        await interaction.response.send_message("That user has no Pokemon to battle with.", ephemeral=True)
        return

    pending[member.id] = {
        "challenger_id": interaction.user.id,
        "challenger_pokemon_id": challenger_pokemon["id"],
        "channel_id": interaction.channel.id,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    bot._save_data()

    await interaction.response.send_message(
        f"Battle request sent to {member.mention} using **{challenger_pokemon['name']}**.\n"
        f"They can use `/acceptbattle @{interaction.user.name}` to fight or `/declinebattle` to decline."
    )


@bot.tree.command(name="acceptbattle", description="Accept a battle request")
@app_commands.describe(member="The user who challenged you")
async def acceptbattle(interaction: discord.Interaction, member: discord.Member):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    if not bot.enable_battles:
        await interaction.response.send_message("Battles are currently disabled.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id)
    pending = bot.pending_battles.get(gid, {})
    request = pending.get(interaction.user.id)
    if not request or request.get("challenger_id") != member.id:
        await interaction.response.send_message("No battle request found from that user.", ephemeral=True)
        return

    challenger_pokemon = bot._get_pokemon_by_id(
        gid, member.id, request.get("challenger_pokemon_id", "")
    )
    if challenger_pokemon is None:
        challenger_pokemon = bot._get_selected_or_first(gid, member.id)
    defender_pokemon = bot._get_selected_or_first(gid, interaction.user.id)

    if challenger_pokemon is None or defender_pokemon is None:
        del pending[interaction.user.id]
        bot._save_data()
        await interaction.response.send_message("Battle cancelled because a Pokemon is missing.", ephemeral=True)
        return

    winner, log, hp_a, hp_b = bot._simulate_battle(challenger_pokemon, defender_pokemon)
    max_hp_a = bot._battle_stats(challenger_pokemon).get("hp", 0)
    max_hp_b = bot._battle_stats(defender_pokemon).get("hp", 0)
    challenger_pokemon["current_hp"] = max(0, min(max_hp_a, int(hp_a)))
    defender_pokemon["current_hp"] = max(0, min(max_hp_b, int(hp_b)))
    challenger_data = bot._ensure_user_data(gid, member.id)
    defender_data = bot._ensure_user_data(gid, interaction.user.id)

    for data in (challenger_data, defender_data):
        stats = data.setdefault("stats", {})
        stats["battles_played"] = stats.get("battles_played", 0) + 1

    if winner == "A":
        challenger_data["stats"]["battles_won"] = challenger_data["stats"].get("battles_won", 0) + 1
        defender_data["stats"]["battles_lost"] = defender_data["stats"].get("battles_lost", 0) + 1
        winner_user = member
        winner_pokemon = challenger_pokemon
        loser_user = interaction.user
    else:
        defender_data["stats"]["battles_won"] = defender_data["stats"].get("battles_won", 0) + 1
        challenger_data["stats"]["battles_lost"] = challenger_data["stats"].get("battles_lost", 0) + 1
        winner_user = interaction.user
        winner_pokemon = defender_pokemon
        loser_user = member

    if bot.battle_reward > 0:
        if winner_user.id == member.id:
            challenger_data["currency"] += bot.battle_reward
        else:
            defender_data["currency"] += bot.battle_reward

    unlocked = []
    unlocked.extend(bot._update_achievements(challenger_data))
    unlocked.extend(bot._update_achievements(defender_data))

    del pending[interaction.user.id]
    bot._save_data()

    lines = [
        f"Battle finished! Winner: {winner_user.mention} with **{winner_pokemon['name']}**.",
        f"{member.mention} used **{challenger_pokemon['name']}** (Lv {challenger_pokemon.get('level', 1)})",
        f"{interaction.user.mention} used **{defender_pokemon['name']}** (Lv {defender_pokemon.get('level', 1)})",
    ]
    if bot.battle_reward > 0:
        lines.append(f"Reward: {bot.battle_reward} coins to {winner_user.mention}")
    if log:
        lines.append("Battle log:\n" + "\n".join(log))
    if unlocked:
        names = ", ".join(d["name"] for d in unlocked)
        lines.append(f"Achievements unlocked: {names}")

    await interaction.response.send_message("\n".join(lines))


@bot.tree.command(name="declinebattle", description="Decline a battle request")
@app_commands.describe(member="The user who challenged you (optional)")
async def declinebattle(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id)
    pending = bot.pending_battles.get(gid, {})
    request = pending.get(interaction.user.id)
    if not request:
        await interaction.response.send_message("You have no pending battle requests.", ephemeral=True)
        return
    if member and request.get("challenger_id") != member.id:
        await interaction.response.send_message("No battle request found from that user.", ephemeral=True)
        return

    del pending[interaction.user.id]
    bot._save_data()
    await interaction.response.send_message("Battle request declined.")


# ============ QUESTS & ACHIEVEMENTS ============

@bot.tree.command(name="quests", description="View your daily and weekly quests")
async def quests(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    if not bot.enable_quests:
        await interaction.response.send_message("Quests are currently disabled.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    bot._ensure_quests(user_data)

    quests_data = user_data.get("quests", {})
    daily = quests_data.get("daily", {})
    weekly = quests_data.get("weekly", {})

    def format_quest(label, quest):
        tasks = quest.get("tasks", {})
        progress = quest.get("progress", {})
        lines = []
        for key, target in tasks.items():
            if key == "catch":
                task_label = "Catch Pokemon"
            elif key == "message":
                task_label = "Send messages"
            else:
                task_label = key
            lines.append(f"- {task_label}: {progress.get(key, 0)}/{target}")
        status = "Complete" if bot._quest_complete(quest) else "In progress"
        if quest.get("claimed"):
            status = "Claimed"
        lines.append(f"Reward: {quest.get('reward', 0)} coins | Status: {status}")
        return f"{label}:\n" + "\n".join(lines)

    text = format_quest("Daily quest", daily) + "\n\n" + format_quest("Weekly quest", weekly)
    await interaction.response.send_message(text)


@bot.tree.command(name="claimquests", description="Claim quest rewards")
@app_commands.choices(period=[
    app_commands.Choice(name="daily", value="daily"),
    app_commands.Choice(name="weekly", value="weekly"),
    app_commands.Choice(name="all", value="all"),
])
async def claimquests(interaction: discord.Interaction, period: Optional[app_commands.Choice[str]] = None):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    if not bot.enable_quests:
        await interaction.response.send_message("Quests are currently disabled.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    bot._ensure_quests(user_data)

    quests_data = user_data.get("quests", {})
    period_value = period.value if period else "all"
    to_check = ["daily", "weekly"] if period_value == "all" else [period_value]

    claimed = []
    total_reward = 0
    for key in to_check:
        quest = quests_data.get(key)
        if not quest:
            continue
        if quest.get("claimed"):
            continue
        if not bot._quest_complete(quest):
            continue
        quest["claimed"] = True
        reward = quest.get("reward", 0)
        user_data["currency"] += reward
        total_reward += reward
        claimed.append(key)

    bot._save_data()

    if not claimed:
        await interaction.response.send_message("No completed quests to claim.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"Claimed {', '.join(claimed)} quest rewards for {total_reward} coins."
    )


@bot.tree.command(name="achievements", description="View your achievements")
async def achievements(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)
    achievements_set = set(user_data.get("achievements", []))
    stats = user_data.get("stats", {})

    lines = []
    for definition in bot._achievement_definitions():
        current = stats.get(definition["stat"], 0)
        if definition["key"] in achievements_set:
            status = "Unlocked"
        else:
            status = f"{current}/{definition['target']}"
        lines.append(f"- {definition['name']}: {status} (Reward {definition['reward']} coins)")

    await interaction.response.send_message("Achievements:\n" + "\n".join(lines))


@bot.tree.command(name="event", description="View the current event")
async def event(interaction: discord.Interaction):
    if not bot.event_name and not bot.event_description and bot.event_xp_multiplier == 1.0:
        await interaction.response.send_message("No active event right now.")
        return
    parts = []
    if bot.event_name:
        parts.append(f"Event: **{bot.event_name}**")
    if bot.event_description:
        parts.append(bot.event_description)
    parts.append(f"XP Multiplier: {bot.event_xp_multiplier}x")
    await interaction.response.send_message("\n".join(parts))


@bot.tree.command(name="battlesettings", description="Admin: view or update battle settings")
@app_commands.describe(enable_battles="Enable battles (true/false)", battle_reward="Coins awarded to winner")
@app_commands.default_permissions(administrator=True)
async def battlesettings(
    interaction: discord.Interaction,
    enable_battles: Optional[bool] = None,
    battle_reward: Optional[int] = None,
):
    updated = []
    if enable_battles is not None:
        bot.enable_battles = enable_battles
        updated.append(f"enable_battles={bot.enable_battles}")
    if battle_reward is not None:
        if battle_reward < 0:
            await interaction.response.send_message("Battle reward cannot be negative.", ephemeral=True)
            return
        bot.battle_reward = battle_reward
        updated.append(f"battle_reward={bot.battle_reward}")

    bot._save_data()
    if not updated:
        await interaction.response.send_message(
            f"Current battle settings:\n"
            f"- enable_battles: {bot.enable_battles}\n"
            f"- battle_reward: {bot.battle_reward}",
            ephemeral=True,
        )
    else:
        await interaction.response.send_message("Updated battle settings: " + ", ".join(updated), ephemeral=True)


@bot.tree.command(name="questsettings", description="Admin: view or update quest settings")
@app_commands.describe(enable_quests="Enable quests (true/false)")
@app_commands.default_permissions(administrator=True)
async def questsettings(interaction: discord.Interaction, enable_quests: Optional[bool] = None):
    updated = []
    if enable_quests is not None:
        bot.enable_quests = enable_quests
        updated.append(f"enable_quests={bot.enable_quests}")

    bot._save_data()
    if not updated:
        await interaction.response.send_message(
            f"Current quest settings:\n"
            f"- enable_quests: {bot.enable_quests}",
            ephemeral=True,
        )
    else:
        await interaction.response.send_message("Updated quest settings: " + ", ".join(updated), ephemeral=True)


@bot.tree.command(name="setevent", description="Admin: set current event details")
@app_commands.describe(
    name="Event name (blank to clear)",
    description="Event description",
    xp_multiplier="XP multiplier (e.g. 1.5)",
)
@app_commands.default_permissions(administrator=True)
async def setevent(
    interaction: discord.Interaction,
    name: Optional[str] = None,
    description: Optional[str] = None,
    xp_multiplier: Optional[float] = None,
):
    updated = []
    if name is not None:
        cleaned = name.strip()
        if cleaned == "":
            bot.event_name = ""
            bot.event_description = ""
            updated.append("event cleared")
        else:
            bot.event_name = cleaned
            updated.append(f"event_name={bot.event_name}")
    if description is not None:
        bot.event_description = description.strip()
        updated.append("event_description updated")
    if xp_multiplier is not None:
        if xp_multiplier < 0:
            await interaction.response.send_message("XP multiplier cannot be negative.", ephemeral=True)
            return
        bot.event_xp_multiplier = xp_multiplier
        updated.append(f"event_xp_multiplier={bot.event_xp_multiplier}")

    bot._save_data()
    if not updated:
        await interaction.response.send_message(
            f"Current event:\n"
            f"- name: {bot.event_name or 'None'}\n"
            f"- description: {bot.event_description or 'None'}\n"
            f"- xp_multiplier: {bot.event_xp_multiplier}",
            ephemeral=True,
        )
    else:
        await interaction.response.send_message("Updated event settings: " + ", ".join(updated), ephemeral=True)


# ============ ADMIN COMMANDS ============

@bot.tree.command(name="addchannel", description="Add current channel to spawn list")
@app_commands.default_permissions(manage_channels=True)
async def addchannel(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id)

    channel_id = interaction.channel.id
    if channel_id not in bot.spawn_channels.get(gid, []):
        if len(bot.spawn_channels.get(gid, [])) >= bot.max_spawn_channels_per_guild:
            await interaction.response.send_message(
                f"Spawn channel limit reached ({bot.max_spawn_channels_per_guild}). Remove one first.",
                ephemeral=True
            )
            return
        bot.spawn_channels[gid].append(channel_id)
        bot._save_data()
        await interaction.response.send_message(f"✅ Added #{interaction.channel.name} to spawn list!")
    else:
        await interaction.response.send_message(f"❌ #{interaction.channel.name} is already in the spawn list!", ephemeral=True)


@bot.tree.command(name="removechannel", description="Remove current channel from spawn list")
@app_commands.default_permissions(manage_channels=True)
async def removechannel(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id)

    channel_id = interaction.channel.id
    if channel_id in bot.spawn_channels.get(gid, []):
        bot.spawn_channels[gid].remove(channel_id)
        bot._save_data()
        await interaction.response.send_message(f"✅ Removed #{interaction.channel.name} from spawn list!")
    else:
        await interaction.response.send_message(f"❌ #{interaction.channel.name} is not in the spawn list!", ephemeral=True)


@bot.tree.command(name="spawnchannels", description="List current spawn channels")
async def spawnchannels(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)

    if not bot.spawn_channels.get(gid):
        await interaction.response.send_message("No spawn channels configured. Use `/addchannel` to add one.")
        return

    channels_list = []
    for channel_id in bot.spawn_channels[gid]:
        channel = bot.get_channel(channel_id)
        if channel:
            channels_list.append(f"• #{channel.name} (ID: {channel_id})")
        else:
            channels_list.append(f"• Unknown Channel (ID: {channel_id})")

    await interaction.response.send_message("**Current Spawn Channels:**\n" + "\n".join(channels_list))


@bot.tree.command(name="forcespawn", description="Force spawn a Pokémon")
@app_commands.default_permissions(administrator=True)
async def forcespawn(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    if not bot.spawn_channels.get(gid):
        bot.spawn_channels[gid] = [interaction.channel.id]
        bot._save_data()

    await interaction.response.send_message("🎲 Forcing a Pokémon spawn...", ephemeral=True)
    await bot.spawn_pokemon(preferred_guild_id=gid, force_channel_id=interaction.channel.id, ignore_window=True, ignore_max=True)


@bot.tree.command(name="givecurrency", description="Staff: Give currency to a user")
@app_commands.describe(member="The user to give currency to", amount="Amount of currency to give")
@app_commands.default_permissions(administrator=True)
async def givecurrency(interaction: discord.Interaction, member: discord.Member, amount: int):
    if amount < 1:
        await interaction.response.send_message("Amount must be at least 1!", ephemeral=True)
        return
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id) if interaction.guild else "global"
    user_data = bot._ensure_user_data(gid, member.id)
    user_data["currency"] += amount
    bot._save_data()
    await interaction.response.send_message(
        f"💰 {member.mention} received **{amount}** PokéCoins from staff!\n"
        f"New balance: **{user_data['currency']}**"
    )


@bot.tree.command(name="addcoins", description="Staff: Add PokéCoins to a user")
@app_commands.describe(member="The user to add coins to", amount="Amount of coins to add (positive)")
@app_commands.default_permissions(administrator=True)
async def addcoins(interaction: discord.Interaction, member: discord.Member, amount: int):
    if amount < 1:
        await interaction.response.send_message("Amount must be at least 1!", ephemeral=True)
        return
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return

    gid = bot._ensure_guild(interaction.guild.id) if interaction.guild else "global"
    user_data = bot._ensure_user_data(gid, member.id)
    user_data["currency"] += amount
    bot._save_data()
    await interaction.response.send_message(
        f"💰 Added **{amount}** PokéCoins to {member.mention}.\nNew balance: **{user_data['currency']}**"
    )


@bot.tree.command(name="removeallpokemons", description="Staff: Remove all Pokemon from a user")
@app_commands.describe(member="The user to remove Pokemon from")
@app_commands.default_permissions(administrator=True)
async def removeallpokemons(interaction: discord.Interaction, member: discord.Member):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    bot._ensure_user_data(gid, member.id)

    removed_count = len(bot.caught_pokemon[gid].get(member.id, []))
    bot.caught_pokemon[gid][member.id] = []
    bot.users_data[gid][member.id]["selected_id"] = None
    bot._save_data()

    await interaction.response.send_message(
        f"Removed **{removed_count}** Pokemon from {member.mention}."
    )


@bot.tree.command(name="train", description="Spend coins to give XP to one of your Pokémon")
@app_commands.describe(pokemon_id="The ID of your Pokémon to train")
async def train(interaction: discord.Interaction, pokemon_id: str):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)

    cost = bot.train_cost
    if user_data["currency"] < cost:
        await interaction.response.send_message(f"You need at least {cost} PokéCoins to train.", ephemeral=True)
        return

    pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
    if pokemon is None:
        await interaction.response.send_message("Pokémon not found! Make sure you have the correct ID.", ephemeral=True)
        return

    user_data["currency"] -= cost
    gained = random.randint(bot.train_xp_min, bot.train_xp_max)
    leveled = bot._add_xp(pokemon, gained)
    bot._save_data()

    await interaction.response.send_message(
        f"🏋️ {pokemon['name']} trained and gained **{gained} XP** "
        f"({'leveled up!' if leveled else 'progress made.'})\n"
        f"Level: {pokemon.get('level', 1)} | XP: {pokemon.get('xp', 0)}/{pokemon.get('level',1)*100}\n"
        f"New balance: {user_data['currency']} PokéCoins"
    )


@bot.tree.command(name="heal", description="Heal your Pokemon for coins")
@app_commands.describe(pokemon_id="Pokemon ID or 'all' to heal all")
async def heal(interaction: discord.Interaction, pokemon_id: Optional[str] = None):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)
    user_data = bot._ensure_user_data(gid, interaction.user.id)

    user_pokemon = bot.caught_pokemon.get(gid, {}).get(interaction.user.id, [])
    if not user_pokemon:
        await interaction.response.send_message("You do not have any Pokemon to heal.", ephemeral=True)
        return

    if pokemon_id is None:
        selected = bot._get_selected_or_first(gid, interaction.user.id)
        if selected is None:
            await interaction.response.send_message("Select a Pokemon first or provide an ID.", ephemeral=True)
            return
        targets = [selected]
    else:
        if pokemon_id.lower() == "all":
            targets = list(user_pokemon)
        else:
            target = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
            if target is None:
                await interaction.response.send_message("Pokemon not found! Make sure you have the correct ID.", ephemeral=True)
                return
            targets = [target]

    needs_heal = []
    for pokemon in targets:
        max_hp = bot._battle_stats(pokemon).get("hp", 0)
        cur_hp = pokemon.get("current_hp", max_hp)
        if not isinstance(cur_hp, int):
            cur_hp = max_hp
        if cur_hp < max_hp:
            needs_heal.append((pokemon, max_hp))
        else:
            pokemon["current_hp"] = max_hp

    if not needs_heal:
        await interaction.response.send_message("All selected Pokemon are already fully healed.", ephemeral=True)
        return

    total_cost = bot.heal_cost * len(needs_heal)
    if user_data["currency"] < total_cost:
        await interaction.response.send_message(
            f"You need {total_cost} coins to heal {len(needs_heal)} Pokemon. "
            f"Current balance: {user_data['currency']}.",
            ephemeral=True,
        )
        return

    user_data["currency"] -= total_cost
    for pokemon, max_hp in needs_heal:
        pokemon["current_hp"] = max_hp
    bot._save_data()

    await interaction.response.send_message(
        f"Healed {len(needs_heal)} Pokemon for {total_cost} coins. "
        f"New balance: {user_data['currency']}."
    )


@bot.tree.command(name="settings", description="Admin: view or update spawn/activity settings")
@app_commands.describe(
    spawn_interval_minutes="Minutes between automatic spawns",
    activity_threshold="Messages needed to trigger an activity spawn",
    activity_cooldown_minutes="Cooldown minutes between activity spawns",
    spawn_window_start="Spawn window start hour (0-23)",
    spawn_window_end="Spawn window end hour (1-24)",
    max_concurrent_spawns="Max concurrent active spawns (0 = unlimited)",
    shiny_odds="1 in N chance for shiny",
    enable_limited_spawns="Enable limited edition spawns (true/false)",
    max_spawn_channels_per_guild="Max spawn channels per guild",
    auto_add_spawn_on_join="Auto-add spawn channel on join (true/false)",
)
@app_commands.default_permissions(administrator=True)
async def settings(
    interaction: discord.Interaction,
    spawn_interval_minutes: Optional[int] = None,
    activity_threshold: Optional[int] = None,
    activity_cooldown_minutes: Optional[int] = None,
    spawn_window_start: Optional[int] = None,
    spawn_window_end: Optional[int] = None,
    max_concurrent_spawns: Optional[int] = None,
    shiny_odds: Optional[int] = None,
    enable_limited_spawns: Optional[bool] = None,
    max_spawn_channels_per_guild: Optional[int] = None,
    auto_add_spawn_on_join: Optional[bool] = None,
):
    updated = []
    if spawn_interval_minutes is not None:
        if spawn_interval_minutes < 1:
            await interaction.response.send_message("Spawn interval must be at least 1 minute.", ephemeral=True)
            return
        bot.spawn_interval_minutes = spawn_interval_minutes
        if random_spawn.is_running():
            random_spawn.change_interval(minutes=bot.spawn_interval_minutes)
        updated.append(f"spawn_interval_minutes={bot.spawn_interval_minutes}")

    if activity_threshold is not None:
        if activity_threshold < 1:
            await interaction.response.send_message("Activity threshold must be at least 1.", ephemeral=True)
            return
        bot.activity_threshold = activity_threshold
        updated.append(f"activity_threshold={bot.activity_threshold}")

    if activity_cooldown_minutes is not None:
        if activity_cooldown_minutes < 0:
            await interaction.response.send_message("Activity cooldown cannot be negative.", ephemeral=True)
            return
        bot.activity_cooldown_minutes = activity_cooldown_minutes
        updated.append(f"activity_cooldown_minutes={bot.activity_cooldown_minutes}")

    if spawn_window_start is not None:
        if not (0 <= spawn_window_start <= 23):
            await interaction.response.send_message("Spawn window start must be 0-23.", ephemeral=True)
            return
        bot.spawn_window_start = spawn_window_start
        updated.append(f"spawn_window_start={bot.spawn_window_start}")

    if spawn_window_end is not None:
        if not (1 <= spawn_window_end <= 24):
            await interaction.response.send_message("Spawn window end must be 1-24.", ephemeral=True)
            return
        bot.spawn_window_end = spawn_window_end
        updated.append(f"spawn_window_end={bot.spawn_window_end}")

    if max_concurrent_spawns is not None:
        if max_concurrent_spawns < 0:
            await interaction.response.send_message("Max concurrent spawns cannot be negative.", ephemeral=True)
            return
        bot.max_concurrent_spawns = max_concurrent_spawns
        updated.append(f"max_concurrent_spawns={bot.max_concurrent_spawns}")

    if shiny_odds is not None:
        if shiny_odds < 1:
            await interaction.response.send_message("Shiny odds must be >= 1.", ephemeral=True)
            return
        bot.shiny_odds = shiny_odds
        updated.append(f"shiny_odds=1/{bot.shiny_odds}")

    if enable_limited_spawns is not None:
        bot.enable_limited_spawns = enable_limited_spawns
        updated.append(f"enable_limited_spawns={bot.enable_limited_spawns}")

    if max_spawn_channels_per_guild is not None:
        if max_spawn_channels_per_guild < 1:
            await interaction.response.send_message("Max spawn channels must be at least 1.", ephemeral=True)
            return
        bot.max_spawn_channels_per_guild = max_spawn_channels_per_guild
        updated.append(f"max_spawn_channels_per_guild={bot.max_spawn_channels_per_guild}")

    if auto_add_spawn_on_join is not None:
        bot.auto_add_spawn_on_join = auto_add_spawn_on_join
        updated.append(f"auto_add_spawn_on_join={bot.auto_add_spawn_on_join}")

    bot._save_data()

    if not updated:
        await interaction.response.send_message(
            f"Current spawn settings:\n"
            f"- spawn_interval_minutes: {bot.spawn_interval_minutes}\n"
            f"- activity_threshold: {bot.activity_threshold}\n"
            f"- activity_cooldown_minutes: {bot.activity_cooldown_minutes}\n"
            f"- spawn_window_start: {bot.spawn_window_start}\n"
            f"- spawn_window_end: {bot.spawn_window_end}\n"
            f"- max_concurrent_spawns: {bot.max_concurrent_spawns}\n"
            f"- shiny_odds: 1/{bot.shiny_odds}\n"
            f"- enable_limited_spawns: {bot.enable_limited_spawns}\n"
            f"- max_spawn_channels_per_guild: {bot.max_spawn_channels_per_guild}\n"
            f"- auto_add_spawn_on_join: {bot.auto_add_spawn_on_join}",
            ephemeral=True,
        )
    else:
        await interaction.response.send_message(
            "Updated spawn settings: " + ", ".join(updated),
            ephemeral=True,
        )


@bot.tree.command(name="economysettings", description="Admin: view or update economy settings")
@app_commands.describe(
    daily_min="Daily reward minimum",
    daily_max="Daily reward maximum",
    train_cost="Pokecoin cost per training",
    heal_cost="Pokecoin cost per heal",
    train_xp_min="Training XP minimum",
    train_xp_max="Training XP maximum",
    starting_balance="Starting balance for new users",
    catch_level_min="Min level for caught Pokemon",
    catch_level_max="Max level for caught Pokemon",
    iv_min="Min IV roll",
    iv_max="Max IV roll",
    xp_multiplier="XP multiplier for gains",
    enable_evolution="Enable level-based evolution (true/false)",
)
@app_commands.default_permissions(administrator=True)
async def economysettings(
    interaction: discord.Interaction,
    daily_min: Optional[int] = None,
    daily_max: Optional[int] = None,
    train_cost: Optional[int] = None,
    heal_cost: Optional[int] = None,
    train_xp_min: Optional[int] = None,
    train_xp_max: Optional[int] = None,
    starting_balance: Optional[int] = None,
    catch_level_min: Optional[int] = None,
    catch_level_max: Optional[int] = None,
    iv_min: Optional[int] = None,
    iv_max: Optional[int] = None,
    xp_multiplier: Optional[float] = None,
    enable_evolution: Optional[bool] = None,
):
    updated = []
    if daily_min is not None:
        bot.daily_min = daily_min
        updated.append(f"daily_min={bot.daily_min}")
    if daily_max is not None:
        bot.daily_max = daily_max
        updated.append(f"daily_max={bot.daily_max}")
    if bot.daily_max < bot.daily_min:
        bot.daily_max = bot.daily_min

    if train_cost is not None:
        bot.train_cost = max(0, train_cost)
        updated.append(f"train_cost={bot.train_cost}")
    if heal_cost is not None:
        bot.heal_cost = max(0, heal_cost)
        updated.append(f"heal_cost={bot.heal_cost}")
    if train_xp_min is not None:
        bot.train_xp_min = train_xp_min
        updated.append(f"train_xp_min={bot.train_xp_min}")
    if train_xp_max is not None:
        bot.train_xp_max = train_xp_max
        updated.append(f"train_xp_max={bot.train_xp_max}")
    if bot.train_xp_max < bot.train_xp_min:
        bot.train_xp_max = bot.train_xp_min

    if starting_balance is not None:
        bot.starting_balance = max(0, starting_balance)
        updated.append(f"starting_balance={bot.starting_balance}")

    if catch_level_min is not None:
        bot.catch_level_min = max(1, catch_level_min)
        updated.append(f"catch_level_min={bot.catch_level_min}")
    if catch_level_max is not None:
        bot.catch_level_max = max(1, catch_level_max)
        updated.append(f"catch_level_max={bot.catch_level_max}")
    if bot.catch_level_max < bot.catch_level_min:
        bot.catch_level_max = bot.catch_level_min

    if iv_min is not None:
        bot.iv_min = max(0, iv_min)
        updated.append(f"iv_min={bot.iv_min}")
    if iv_max is not None:
        bot.iv_max = max(0, iv_max)
        updated.append(f"iv_max={bot.iv_max}")
    if bot.iv_max < bot.iv_min:
        bot.iv_max = bot.iv_min

    if xp_multiplier is not None:
        bot.xp_multiplier = max(0, xp_multiplier)
        updated.append(f"xp_multiplier={bot.xp_multiplier}")

    if enable_evolution is not None:
        bot.enable_evolution = enable_evolution
        updated.append(f"enable_evolution={bot.enable_evolution}")

    bot._save_data()

    if not updated:
        await interaction.response.send_message(
            f"Current economy settings:\n"
            f"- daily_min/daily_max: {bot.daily_min}/{bot.daily_max}\n"
            f"- train_cost: {bot.train_cost}, heal_cost: {bot.heal_cost}\n"
            f"- train_xp: {bot.train_xp_min}-{bot.train_xp_max}\n"
            f"- starting_balance: {bot.starting_balance}\n"
            f"- catch_level: {bot.catch_level_min}-{bot.catch_level_max}\n"
            f"- iv_range: {bot.iv_min}-{bot.iv_max}\n"
            f"- xp_multiplier: {bot.xp_multiplier}\n"
            f"- enable_evolution: {bot.enable_evolution}",
            ephemeral=True,
        )
    else:
        await interaction.response.send_message(
            "Updated economy settings: " + ", ".join(updated),
            ephemeral=True,
        )


@bot.tree.command(name="marketsettings", description="Admin: view or update market/auction settings")
@app_commands.describe(
    listing_tax_percent="Percent taken from seller on market sales",
    min_auction_bid="Minimum starting/bid for auctions",
    auction_duration_hours="Auction duration in hours",
    max_listings_per_user="Max active listings per user",
    max_auctions_per_user="Max active auctions per user",
)
@app_commands.default_permissions(administrator=True)
async def marketsettings(
    interaction: discord.Interaction,
    listing_tax_percent: Optional[float] = None,
    min_auction_bid: Optional[int] = None,
    auction_duration_hours: Optional[int] = None,
    max_listings_per_user: Optional[int] = None,
    max_auctions_per_user: Optional[int] = None,
):
    updated = []
    if listing_tax_percent is not None:
        if listing_tax_percent < 0 or listing_tax_percent > 100:
            await interaction.response.send_message("Listing tax must be between 0 and 100.", ephemeral=True)
            return
        bot.listing_tax_percent = listing_tax_percent
        updated.append(f"listing_tax_percent={bot.listing_tax_percent}")

    if min_auction_bid is not None:
        bot.min_auction_bid = max(1, min_auction_bid)
        updated.append(f"min_auction_bid={bot.min_auction_bid}")

    if auction_duration_hours is not None:
        bot.auction_duration_hours = max(1, auction_duration_hours)
        updated.append(f"auction_duration_hours={bot.auction_duration_hours}")

    if max_listings_per_user is not None:
        bot.max_listings_per_user = max(1, max_listings_per_user)
        updated.append(f"max_listings_per_user={bot.max_listings_per_user}")

    if max_auctions_per_user is not None:
        bot.max_auctions_per_user = max(1, max_auctions_per_user)
        updated.append(f"max_auctions_per_user={bot.max_auctions_per_user}")

    bot._save_data()

    if not updated:
        await interaction.response.send_message(
            f"Current market settings:\n"
            f"- listing_tax_percent: {bot.listing_tax_percent}\n"
            f"- min_auction_bid: {bot.min_auction_bid}\n"
            f"- auction_duration_hours: {bot.auction_duration_hours}\n"
            f"- max_listings_per_user: {bot.max_listings_per_user}\n"
            f"- max_auctions_per_user: {bot.max_auctions_per_user}",
            ephemeral=True,
        )
    else:
        await interaction.response.send_message(
            "Updated market settings: " + ", ".join(updated),
            ephemeral=True,
        )


@bot.event
async def on_message(message):
    if message.author.bot or message.guild is None:
        return

    gid = bot._ensure_guild(message.guild.id)
    bot.activity_counts[gid] = bot.activity_counts.get(gid, 0) + 1
    bot._award_message_xp(gid, message.author.id)

    now = datetime.now()
    last_spawn = bot.last_spawn_times.get(gid)
    cooldown_passed = not last_spawn or (now - last_spawn) >= timedelta(minutes=bot.activity_cooldown_minutes)
    threshold_hit = bot.activity_counts.get(gid, 0) >= bot.activity_threshold

    if threshold_hit and cooldown_passed:
        await bot.spawn_pokemon(preferred_guild_id=gid)

    await bot.process_commands(message)


# ============ AUCTION COMMANDS ============

@bot.tree.command(name="auction", description="Auction system for Pokémon")
@app_commands.describe(
    action="Auction action: list, create, or bid",
    args="For create: <pokemon_id> <starting_bid> | For bid: <auction_id> <amount>"
)
@app_commands.choices(action=[
    app_commands.Choice(name="list", value="list"),
    app_commands.Choice(name="create", value="create"),
    app_commands.Choice(name="bid", value="bid"),
])
async def auction(interaction: discord.Interaction, action: app_commands.Choice[str], args: str = None):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    gid = bot._ensure_guild(interaction.guild.id)

    if action.value == "list":
        if not bot.auctions.get(gid):
            await interaction.response.send_message("No active auctions found!")
            return

        embed = discord.Embed(title="Active Auctions", color=0xFFD700)
        active_count = 0

        for auction_id, auction_data in list(bot.auctions[gid].items())[:5]:
            if datetime.now() > auction_data["end_time"]:
                continue

            try:
                seller = await bot.fetch_user(auction_data["seller"])
                seller_name = seller.display_name
            except:
                seller_name = "Unknown"

            pokemon = auction_data["pokemon"]
            time_left = auction_data["end_time"] - datetime.now()
            hours_left = max(0, int(time_left.total_seconds() / 3600))
            minutes_left = max(0, int((time_left.total_seconds() % 3600) / 60))

            bidder_info = "No bids yet"
            if auction_data["bidder"]:
                try:
                    bidder = await bot.fetch_user(auction_data["bidder"])
                    bidder_info = f"Highest bidder: {bidder.display_name}"
                except:
                    bidder_info = "Highest bidder: Unknown"

            iv_total = sum(pokemon["ivs"].values())
            embed.add_field(
                name=f"🎟️ {pokemon['name']} (ID: {auction_id[:8]})",
                value=f"Seller: {seller_name}\nCurrent Bid: {auction_data['current_bid']} PokéCoins\n"
                      f"IV Total: {iv_total}/186\n{bidder_info}\nTime left: {hours_left}h {minutes_left}m",
                inline=False
            )
            active_count += 1

        if active_count == 0:
            await interaction.response.send_message("No active auctions found!")
        else:
            await interaction.response.send_message(embed=embed)

    elif action.value == "create":
        if args is None:
            await interaction.response.send_message(
                "Usage: `/auction create <pokemon_id> <starting_bid>`\nExample: `/auction create abc12345 500`",
                ephemeral=True
            )
            return

        try:
            args_list = args.split()
            pokemon_id = args_list[0]
            starting_bid = int(args_list[1])
        except:
            await interaction.response.send_message(
                "Usage: `/auction create <pokemon_id> <starting_bid>`\nExample: `/auction create abc12345 500`",
                ephemeral=True
            )
            return

        if starting_bid < bot.min_auction_bid:
            await interaction.response.send_message(
                f"Starting bid must be at least {bot.min_auction_bid} PokéCoins!",
                ephemeral=True
            )
            return

        pokemon = bot._get_pokemon_by_id(gid, interaction.user.id, pokemon_id)
        if pokemon is None:
            await interaction.response.send_message("Pokémon not found! Make sure you have the correct ID.", ephemeral=True)
            return

        # Enforce max auctions per user
        if len([a for a in bot.auctions.get(gid, {}).values() if a.get("seller") == interaction.user.id]) >= bot.max_auctions_per_user:
            await interaction.response.send_message(
                f"You have reached the max of {bot.max_auctions_per_user} active auctions.",
                ephemeral=True
            )
            return

        if starting_bid < bot.min_auction_bid:
            await interaction.response.send_message(
                f"Starting bid must be at least {bot.min_auction_bid} PokéCoins!",
                ephemeral=True
            )
            return

        auction_id = bot._generate_auction_id()
        end_time = datetime.now() + timedelta(hours=bot.auction_duration_hours)

        bot.auctions.setdefault(gid, {})[auction_id] = {
            "seller": interaction.user.id,
            "pokemon": pokemon.copy(),
            "current_bid": starting_bid,
            "bidder": None,
            "end_time": end_time,
            "channel_id": interaction.channel.id
        }

        bot._remove_pokemon_by_id(gid, interaction.user.id, pokemon["id"])
        bot._save_data()

        iv_total = sum(pokemon["ivs"].values())
        embed = discord.Embed(
            title=f"🎟️ New Auction: {pokemon['name']}",
            description=f"Auction ID: `{auction_id[:8]}`",
            color=0xFFD700
        )
        embed.add_field(name="Starting Bid", value=f"**{starting_bid}** PokéCoins", inline=True)
        embed.add_field(name="IV Total", value=f"{iv_total}/186", inline=True)
        embed.add_field(name="Ends In", value=f"{bot.auction_duration_hours} hours", inline=True)
        embed.add_field(
            name="How to Bid",
            value=f"Use `/auction bid {auction_id[:8]} <amount>`",
            inline=False
        )
        embed.set_footer(text=f"Seller: {interaction.user.display_name}")

        await interaction.response.send_message(embed=embed)

    elif action.value == "bid":
        if args is None:
            await interaction.response.send_message(
                "Usage: `/auction bid <auction_id> <amount>`\nExample: `/auction bid abc12345 600`",
                ephemeral=True
            )
            return

        try:
            args_list = args.split()
            auction_id_input = args_list[0]
            bid_amount = int(args_list[1])
        except:
            await interaction.response.send_message(
                "Usage: `/auction bid <auction_id> <amount>`\nExample: `/auction bid abc12345 600`",
                ephemeral=True
            )
            return

        found_auction_id = None
        for aid in bot.auctions.get(gid, {}):
            if aid.lower().startswith(auction_id_input.lower()):
                found_auction_id = aid
                break

        if found_auction_id is None:
            await interaction.response.send_message("Auction not found!", ephemeral=True)
            return

        auction_data = bot.auctions[gid][found_auction_id]

        if datetime.now() > auction_data["end_time"]:
            await interaction.response.send_message("This auction has already ended!", ephemeral=True)
            return

        if interaction.user.id == auction_data["seller"]:
            await interaction.response.send_message("You cannot bid on your own auction!", ephemeral=True)
            return

        bidder_data = bot._ensure_user_data(gid, interaction.user.id)
        if bidder_data["currency"] < bid_amount:
            await interaction.response.send_message("You don't have enough PokéCoins for this bid!", ephemeral=True)
            return

        if bid_amount < bot.min_auction_bid:
            await interaction.response.send_message(
                f"Bid must be at least {bot.min_auction_bid} PokéCoins!",
                ephemeral=True
            )
            return

        if bid_amount <= auction_data["current_bid"]:
            await interaction.response.send_message(
                f"Bid must be higher than current bid of **{auction_data['current_bid']}** PokéCoins!",
                ephemeral=True
            )
            return

        # Refund previous bidder
        if auction_data["bidder"] is not None:
            previous_bidder_data = bot._ensure_user_data(gid, auction_data["bidder"])
            previous_bidder_data["currency"] += auction_data["current_bid"]

        # Deduct from new bidder
        bidder_data["currency"] -= bid_amount
        auction_data["current_bid"] = bid_amount
        auction_data["bidder"] = interaction.user.id

        bot._save_data()

        await interaction.response.send_message(
            f"✅ {interaction.user.mention} placed a bid of **{bid_amount}** PokéCoins on **{auction_data['pokemon']['name']}**!"
        )


# ============ AUCTION EXPIRATION CHECKER ============

@tasks.loop(minutes=1)
async def check_auction_expirations():
    current_time = datetime.now()
    expired = []

    for gid, guild_auctions in list(bot.auctions.items()):
        for auction_id, auction_data in list(guild_auctions.items()):
            if current_time > auction_data["end_time"]:
                expired.append((gid, auction_id, auction_data))

    for gid, auction_id, auction_data in expired:
        try:
            if auction_data["bidder"] is not None:
                seller_data = bot._ensure_user_data(gid, auction_data["seller"])
                seller_data["currency"] += auction_data["current_bid"]

                bot._ensure_user_data(gid, auction_data["bidder"])
                bot.caught_pokemon[gid][auction_data["bidder"]].append(auction_data["pokemon"])

                try:
                    channel = bot.get_channel(auction_data.get("channel_id"))
                    if channel:
                        winner = await bot.fetch_user(auction_data["bidder"])
                        await channel.send(
                            f"🎊 Auction ended! {winner.mention} won **{auction_data['pokemon']['name']}** "
                            f"for **{auction_data['current_bid']}** PokéCoins!"
                        )
                except:
                    pass
            else:
                bot._ensure_user_data(gid, auction_data["seller"])
                bot.caught_pokemon[gid][auction_data["seller"]].append(auction_data["pokemon"])

                try:
                    channel = bot.get_channel(auction_data.get("channel_id"))
                    if channel:
                        seller = await bot.fetch_user(auction_data["seller"])
                        await channel.send(
                            f"📭 Auction for **{auction_data['pokemon']['name']}** ended with no bids. "
                            f"Returned to {seller.mention}."
                        )
                except:
                    pass

            if gid in bot.auctions and auction_id in bot.auctions[gid]:
                del bot.auctions[gid][auction_id]
            bot._save_data()
        except Exception as e:
            print(f"Error processing expired auction: {e}")


@check_auction_expirations.before_loop
async def before_auction_check():
    await bot.wait_until_ready()


# ============ PREFIX COMMANDS ============

@bot.tree.command(name="listchannels", description="Admin: list text channels the bot can see")
@app_commands.default_permissions(administrator=True)
async def listchannels_slash(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return

    channels = []
    for guild in bot.guilds:
        for channel in guild.channels:
            if isinstance(channel, discord.TextChannel):
                channels.append(f"**{guild.name}** - #{channel.name} (ID: {channel.id})")

    if channels:
        await interaction.response.send_message("Available channels:\n" + "\n".join(channels[:10]), ephemeral=True)
    else:
        await interaction.response.send_message("No channels found.", ephemeral=True)


@bot.tree.command(name="synccommands", description="Admin: manually sync slash commands")
@app_commands.default_permissions(administrator=True)
async def synccommands_slash(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    try:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
    except Exception:
        pass
    try:
        bot._sanitize_data()
        synced = await bot.sync_all_commands()
        if interaction.response.is_done():
            await interaction.followup.send(f"Synced {len(synced)} slash commands.", ephemeral=True)
        else:
            await interaction.response.send_message(f"Synced {len(synced)} slash commands.", ephemeral=True)
    except Exception as e:
        if interaction.response.is_done():
            await interaction.followup.send(f"Error syncing: {e}", ephemeral=True)
        else:
            await interaction.response.send_message(f"Error syncing: {e}", ephemeral=True)


@bot.event
async def on_guild_join(guild: discord.Guild):
    gid = bot._ensure_guild(guild.id)
    added = False
    if bot.auto_add_spawn_on_join and not bot.spawn_channels.get(gid):
        for channel in guild.text_channels:
            if channel.permissions_for(guild.me).send_messages:
                if len(bot.spawn_channels.get(gid, [])) < bot.max_spawn_channels_per_guild:
                    bot.spawn_channels[gid].append(channel.id)
                    bot._save_data()
                    try:
                        await channel.send("✅ This channel has been added for Pokémon spawns. Use `/removechannel` or `/addchannel` to change it.")
                    except Exception:
                        pass
                    added = True
                break
    if not added:
        bot._save_data()


@bot.event
async def on_ready():
    bot._sanitize_data()
    print(f'Logged in as {bot.user.name} ({bot.user.id})')
    print("=" * 50)
    print("Bot is ready and connected to the following servers:")
    for guild in bot.guilds:
        print(f"  • {guild.name} (ID: {guild.id})")

    print("\nAvailable text channels:")
    for guild in bot.guilds:
        for channel in guild.channels:
            if isinstance(channel, discord.TextChannel):
                print(f"  • {guild.name}: #{channel.name} (ID: {channel.id})")

    # Sync slash commands
    try:
        synced = await bot.sync_all_commands()
        print(f"\nSynced {len(synced)} slash commands")
    except Exception as e:
        print(f"\n❌ Error syncing commands: {e}")

    print("=" * 50)
    print("Bot is now running! Use /addchannel to set up spawn channels.")

    # Start background tasks
    if not random_spawn.is_running():
        random_spawn.start()
    if not check_auction_expirations.is_running():
        check_auction_expirations.start()


# ============ RUN BOT ============

try:
    bot.run(DISCORD_TOKEN)
except discord.LoginFailure:
    print("Error: Invalid bot token. Please check your DISCORD_BOT_TOKEN in the .env file")
    print("Make sure you've copied the correct token from the Discord Developer Portal")
except Exception as e:
    print(f"Error starting bot: {e}")
