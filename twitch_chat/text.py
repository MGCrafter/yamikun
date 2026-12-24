"""Textprüfung für AutoMod: unsichtbare Zeichen entfernen und Webadressen erkennen."""
from __future__ import annotations

import re
import unicodedata

# Zeichen ohne Darstellung: Formatzeichen, Variantenwähler, Steuerzeichen. Die sichtbaren
# arabischen Zahlzeichen führt Unicode ebenfalls als Formatzeichen; sie bleiben erhalten.
# Die Flaggen von England, Schottland und Wales bestehen nur aus solchen Zeichen hinter
# einer schwarzen Flagge und wären sonst nicht mehr zu unterscheiden.
_FLAGS = "|".join("".join(chr(0xE0000 + ord(c)) for c in code) for code in ("gbeng", "gbsct", "gbwls"))
INVISIBLE = re.compile(
    f"(\U0001f3f4(?:{_FLAGS})\U000e007f)|"
    "[\\x00-\\x08\\x0e-\\x1b\\x7f-\\x84\\x86-\\x9f\u00ad\u034f\u061c\u070f\u17b4\u17b5\u180b-\u180f\u200b-\u200f"
    "\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\ufff0-\ufffb\U00013430-\U0001343f\U0001bca0-\U0001bca3"
    "\U0001d159\U0001d173-\U0001d17a\U000e0000-\U000e0fff]")
# Diese Zeichen sieht man nur als Lücke, obwohl Unicode sie als Buchstaben oder Symbole führt.
BLANK = re.compile("[\u115f\u1160\u2800\u3164\uffa0]")


def visible_text(text: str, blank: str = "") -> str:
    return INVISIBLE.sub(lambda match: match[1] or "", BLANK.sub(blank, text))


def normalize_text(text: str, blank: str = "") -> str:
    """Nur für Vergleiche: gleich aussehende Texte sollen gleich sein."""
    # Unsichtbare Zeichen zuerst: Zwischen Buchstabe und Akzent verhindern sie sonst das Zusammensetzen.
    text = unicodedata.normalize("NFKC", visible_text(text, blank))
    return " ".join(visible_text(text, blank).casefold().split())


# Endungen, die in keinem Satz als Wort vorkommen: Sie zählen immer als Webadresse.
ADDRESS_ENDINGS = frozenset("""
    com net org de ch li lu eu uk nl pl dk ru ua tv io co cc ly biz xyz pw tk ws cn jp br su icu cyou sbs cfd xxx
""".split())
# Zwar Wörter, aber selten das nächste im Satz: Davor ist ein unbekannter Name fast immer eine Adresse.
SITE_ENDINGS = frozenset("app dev shop store site website club click casino bet poker porn sex cam webcam cz".split())
# Bei Spam beliebte Endungen, die oft auch das nächste Wort sind: „bestviewers.live“ ist eine
# Adresse, „bin wieder da.live um 8“ nur ein fehlendes Leerzeichen. Hier zählt, was drum herum steht.
WORD_ENDINGS = frozenset("info online top live pro link vip fun ai win fr space world life today buzz monster tech".split())
# „look.at this“ und „nice.to meet you“ gegen „orf.at“ und „bs.to“: Hier zählt auch das Wort danach.
ENGLISH_ENDINGS = frozenset({"at", "to"})
ENGLISH_NEXT = re.compile(r"""\s+(?:\d|(?:
    a|an|the|this|that|these|those|it|its|me|my|you|your|him|his|her|us|our|them|their|what|which|who|how|where|
    all|any|every|everyone|everybody|each|some|someone|other|least|most|first|last|once|home|work|school|night|noon|
    times|level|lvl|half|full|max|be|do|get|go|have|help|join|keep|kill|know|learn|leave|let|listen|look|lose|make|
    find|give|buy|eat|come|play|put|quit|read|run|say|see|show|sleep|start|stay|stop|take|talk|tell|think|try|use|
    wait|watch|win|beat|become|celebrate|clear|drink|enjoy|fight|finish|focus|move|open|pass|pay|pick|reach|save|send|stream|
    survive|turn|wake|walk|work|write)\b)""", re.X)

# Programme und Techniken, von denen im Chat ohne Link die Rede ist.
PRODUCTS = frozenset({"asp.net", "ado.net", "vb.net", "battle.net", "paint.net"})
TITLES = frozenset({"dr", "prof", "mr", "mrs", "ms", "hr", "st"})
# Mitten im Satz ist ein unbekanntes Wort vor „.live“ meist nur ein Wort. Nach diesen folgt eher eine Adresse.
POINTERS = frozenset("""
    auf bei unter über ueber via hier mal kennt kennst kanal channel siehe besuch besuche besucht check checke checkt
    schau schaut guck guckt klick klicke klickt kauf kaufe kauft hol holt nutz nutze nutzt probier probiert domain
    seite website webseite shop link url adresse heißt heisst at on to by visit out see try use join go click here buy
    get site page called viewers viewer views followers follower skins free gratis cheap bonus giveaway nitro casino
""".split())
# Nach einem Gruß beginnt die eigentliche Nachricht erst.
GREETINGS = frozenset("""
    hey hi hai hello hallo hallöchen moin servus huhu heyho hiya yo leute guys chat zusammen all everyone everybody streamer
""".split())
# So heißen Seiten, die im Twitch-Chat beworben werden, auch mitten im Satz.
PROMOTION = re.compile(r"\d[^\W\d]|[^\W\d]\d|viewer|follow|zuschauer|stream|twitch|boost|skins|csgo|smm|promo|gratis|cheap|"
                       r"free|crypto|girls")
# So klingt eine Nachricht, die für eine Seite wirbt.
ADVERTISING = re.compile(r"\b(?:viewers?|followers?|zuschauer|skins|spins|cheap|free|gratis|günstig\w*|billig\w*|bestell\w*|"
                         r"klick\w*|click|boosting|visit|bonus|rabatt|discount|giveaway|earn|nudes|the best)\b")
# Bekannte Namen, von denen im Chat ständig die Rede ist. Ganz allein ist „twitch.live“ trotzdem eine Adresse.
FAMILIAR = frozenset("""
    twitch twitchcon youtube yt discord steam instagram insta tiktok netflix spotify amazon paypal facebook twitter reddit
    snapchat whatsapp google chatgpt roblox cs2 csgo viewer viewern follower followern boost
""".split())

ORDINARY_WORDS = frozenset(word.casefold() for word in """
    ich du er sie es wir ihr mich mir dich dir ihn ihm ihnen uns euch sich man mein meine meinem meinen meiner meins
    dein deine deinem deinen deiner deins sein seine seinem seinen seiner unser unsere euer eure eurer der die das den
    dem des ein eine einen einem einer eins kein keine keinen keinem keiner keins dieser diese dieses diesen diesem
    jeder jede jedes jeden jedem alle alles allen aller welche welcher welches wer wie was wo wann warum wieso weshalb
    wohin woher wen wem etwas nix nichts niemand jemand viel viele vielen mehr weniger wenig wenige und oder aber denn
    weil wenn als ob dass damit doch sondern sowie bzw usw evtl ca inkl exkl max min nr bspw ggf in im an am auf aus
    bei beim mit nach von vom zu zum zur für fürs über unter vor hinter neben zwischen durch gegen nicht ned ohne um
    bis seit ab wegen trotz während ans ins ja jo jap jep jup jawohl nein nö nee ne nope ok oki okay okey okido klar
    genau eben halt mal so sooo auch noch schon nur erst nun jetzt gleich sofort bald spät später früh früher eher
    immer nie niemals oft manchmal selten wieder nochmal nochmals einmal zweimal dreimal heute morgen gestern abends
    morgens mittags nachts abend mittag nacht vormittag nachmittag übermorgen vorgestern hier da dort drin drinnen
    draußen oben unten links rechts hinten vorne vorn mitte nirgends irgendwo irgendwie irgendwann irgendwas überall
    weg zurück zurueck raus rein rauf runter rüber rum hin her los dran drauf dabei dafür dagegen daher dahin damals
    danach daneben daran darauf daraus darum davon davor dazu dazwischen sonst trotzdem deshalb deswegen also dann
    außerdem allerdings eigentlich vielleicht bestimmt sicher wohl ziemlich sehr ganz echt wirklich total voll mega
    ultra super hammer krass fast kaum gar überhaupt sogar zumindest wenigstens mindestens höchstens ungefähr etwa
    genug fertig vorbei zusammen allein alleine gemeinsam gerade grad grade kurz lang lange länger kürzer gut gute
    guten guter gutes besser beste besten bester bestes schlecht schlechter schlimm schlimmer schön schöne schoen
    schöner schönen schönes geil geiler geile geiles nice cool coole cooler cooles toll tolle toller stark starker
    starke lustig witzig traurig müde muede wach krank gesund glücklich froh sauer böse lieb liebe lieber nett süß
    suess hübsch hässlich komisch seltsam verrückt dumm doof blöd bescheuert schlau klug richtig falsch wahr echte neu
    neue neuer neues neuen alt alte alter altes jung groß grosse großer großes klein kleine kleiner kleines hoch höher
    niedrig tief leicht leichter schwer schwerer schwierig einfach schnell schneller langsam langsamer laut lauter
    leise heiß warm kalt kälter nass trocken hell dunkel leer offen frei möglich unmöglich nötig wichtig egal normal
    perfekt genial herrlich wunderbar großartig unglaublich unfassbar schade peinlich langweilig spannend interessant
    nervig anstrengend teuer reich arm kaputt tot down stabil sauber dreckig brutal heftig wild chillig entspannt
    entspannend gemütlich ordentlich anständig sinnlos unnötig nutzlos rot blau grün gelb schwarz weiß lila rosa pink
    orange grau braun bunt bin bist ist sind seid war warst waren wart wär wäre wären sei gewesen hab habe hast hat
    haben habt hatte hattest hatten hätte hätten werd werde wirst wird werden werdet wurde wurden würde würden worden
    kann kannst können könnt konnte konnten könnte könnten muss musst müssen müsst musste müsste soll sollst sollen
    sollte sollten will willst wollen wollt wollte wollten mag magst mögen mochte möchte möchten darf darfst dürfen
    durfte dürfte mach mache machst macht machen machte tu tue tust tut tun tat geh gehe gehst geht gehen ging gingen
    komm komme kommst kommt kommen kam kamen sag sage sagst sagt sagen sagte seh sehe siehst sieht sehen sah schau
    schaue schaust schaut schauen schaute guck gucke guckst guckt gucken guckte kuck weißt wissen wusste wüsste glaub
    glaube glaubst glaubt glauben dachte denk denke denkst denkt denken find finde findest findet finden fand spiel
    spiele spielst spielt spielen spielte lauf laufe läuft laufen lief steh stehe steht stehen stand sitz sitze sitzt
    sitzen lieg liege liegt liegen lag bleib bleibe bleibst bleibt bleiben blieb nimm nehme nimmst nimmt nehmen nahm
    gib gebe gibst gibt geben gab hol hole holt holen holte bring bringe bringt bringen brachte brauch brauche
    brauchst braucht brauchen brauchte hör höre hörst hört hören hörte les lese liest lesen las schreib schreibe
    schreibst schreibt schreiben schrieb red rede redest redet reden ess esse isst essen aß trink trinke trinkt
    trinken schlaf schlafe schläfst schläft schlafen schlief warte wartet warten wartete heiße heißt heißen meint
    meinst meinte passt passen passte klappt klappte stimmt stimmte reicht reichte fehlt fehlte lohnt nervt nervte
    lacht lachte lebt lebte stirbt sterben starb kauf kaufe kauft kaufen kaufte kost kostet kosten zahl zahle zahlt
    freu freue freut gefällt gefiel hoff hoffe hofft hoffentlich versuch versuche versucht probier probiere helf helfe
    hilft hilf helfen half verlier verliere verliert gewinn gewinne gewinnt gewann treff treffe trifft traf fang fange
    fängt fing hau haue haut ruf rufe ruft leg lege legt leid tschüss schick schicke schickt zeig zeige zeigt zieh
    ziehe zieht zog fall falle fällt fiel dreh drehe dreht fahr fahre fährt fuhr flieg fliege fliegt schieß schieße
    schießt schoss stell stelle stellt setz setze setzt kenn kenne kennst kennt kannte wette wünsch wünsche wünscht
    vermiss vermisse verstehe verstehst versteht verstand vergiss gehört erzähl erzähle erzählt getan getroffen
    getestet getrunken getragen getauscht geteilt getippt getötet besiegt bekommen bekomme bekommt bekam beendet
    bestellt bezahlt bezahlen benutzt besucht betrunken bereit bestanden begonnen beginnt behalten beleidigt erledigt
    erreicht erwischt erwartet erklärt erkannt erkältet erschienen erfahren erhalten entspann entschieden enttäuscht
    entdeckt entfernt entwickelt offline afk hallo hallöchen hi hey heyho huhu hai moin servus tach tschau ciao bye
    cya bb gn gn8 gm nabend grüße gruß willkommen danke dankeschön dank bitte bitteschön sorry entschuldigung sry pls
    plz thx ty tysm np yw gz glückwunsch ach oh ah äh ähm hm hmm hmmm mhm aha ups uff puh boah boa woah wow yay juhu
    yeah yep yup hurra autsch igitt pfui lol lul rofl lmao lmfao xd kek kekw omg omfg wtf wth idk ikr imo imho tbh ngl
    fr btw brb irl gg ggs wp ez gl hf glhf rip pog poggers pogchamp sus cringe based cap capping unfair knapp close
    clutch erfolg bock comeback setup overlay content trailer noob noobs nerd bro bruder brudi digga digger diggah
    dicka alda alder junge jungs mann männer frau frauen mädel mädels mädchen leute leuten freund freunde freundin
    freunden kumpel chat chatter stream streams streamer streamerin zuschauer community mod mods moderator admin raid
    raids sub subs follow emote emotes clip clips kanal channel dc ts teamspeak ingame lobby server ping lags fps
    spieler spielerin game games gamer gaming runde runden match matches level map maps boss bosse quest quests team
    teams gegner endboss skill skills loot waffe waffen welt leben tod sieg niederlage punkt punkte platz rang rank
    ranked turnier finale halbfinale folge folgen staffel teil teile video videos film filme serie serien song songs
    lied lieder musik mucke ton sound mikro mic kamera bild bilder foto fotos bildschirm monitor tastatur maus headset
    handy pc rechner laptop konsole controller internet wlan update updates patch bug bugs fehler problem probleme
    frage fragen antwort antworten thema themen idee ideen ahnung grund gründe plan pläne sinn spaß spaßig witz witze
    meinung sache sachen ding dinge zeug quatsch mist scheiß scheiße kacke dreck müll tag tage tagen woche wochen
    wochenende monat monate jahr jahre jahren stunde stunden minute minuten sekunde sekunden uhr uhrzeit zeit zeiten
    moment augenblick pause ende anfang beginn schluss feierabend urlaub ferien geburtstag weihnachten silvester
    ostern montag dienstag mittwoch donnerstag freitag samstag sonnabend sonntag mo di mi do sa januar februar märz
    april mai juni juli august september oktober november dezember frühling sommer herbst winter arbeit schule uni job
    chef kollege kollegen lehrer klasse prüfung klausur haus hause zuhause wohnung zimmer küche bett tisch stuhl tür
    fenster garten stadt dorf straße auto bus bahn zug rad geld preis preise kaffee tee bier wasser pizza döner burger
    pommes kuchen brot käse frühstück mittagessen abendessen hunger durst kopf hand hände fuß füße auge augen ohr
    ohren nase mund herz bauch rücken familie mama mutter papa vater eltern schwester oma opa kind kinder baby sohn
    tochter hund hunde katze katzen kater vogel tier tiere wetter regen schnee sonne wind eis feuer luft licht name
    namen wort wörter satz sprache deutsch englisch null zwei drei vier fünf sechs sieben acht neun zehn elf zwölf
    hundert tausend erste ersten zweite dritte letzte letzten letzter letztes nächste nächsten nächster nächstes halbe
    halb viertel paar rest hälfte seite i me my mine you your yours he him his she hers it its we us our ours they
    them their theirs this that these those who whom whose which what when where why how one ones someone something
    somebody anyone anything anybody everyone everything everybody noone nobody nothing none all any both each every
    few many much most more less some other others another same such own a the and or but if because cuz coz cause
    than then though although while until unless since once of off on onto into out over under up about above after
    again against along around at away back before behind below beside between by during except for from inside near
    outside past through till to together toward towards with within without is are were be been being have has had
    having does did done doing dont don't can cant cannot could couldnt wont would wouldnt shall should shouldnt may
    might must aint isnt wasnt arent werent didnt doesnt hasnt havent ive ill id youre youve hes shes theyre thats
    whats lets gonna wanna gotta kinda sorta dunno yes ya yea no nah nay sure alright right wrong true false maybe
    perhaps really very too quite pretty just only even still yet already always never ever often sometimes usually
    now soon later today tonight tomorrow yesterday here there everywhere somewhere anywhere nowhere home well good
    better great greater bad worse worst awesome amazing incredible insane crazy sick fine perfect beautiful lovely
    cute sweet funny weird strange sad happy angry mad tired bored boring scary creepy hard harder easy easier
    difficult simple faster slow slower quick quickly early late long longer short shorter big bigger small smaller
    huge tiny high low hot cold new old young ready open closed broken dead alive lost gone finished safe dirty clean
    dark light loud quiet terrible horrible awful annoying stupid dumb smart clever interesting exciting important
    possible impossible different special serious honest obvious exactly actually basically literally definitely
    totally absolutely finally probably apparently seriously honestly nearly almost enough get gets got getting go
    goes going went come comes coming came see sees seeing saw seen look looks looking looked watch watches watching
    watched play plays playing played say says saying said tell tells told talk talks talking think thinks thinking
    thought know knows knew known want wants wanted need needs needed like likes liked love loves loved hate hates
    hated make makes making made take takes taking took taken give gives giving gave given finds found try tries
    trying tried started stop stops stopped stay stays stayed wait waits waiting waited hope hopes hoped feel feels
    feeling felt keep keeps kept let put puts use uses used work works working worked run runs running ran walk walks
    walking wins winning won lose loses losing dies dying died kill kills killing killed eat eating ate drink drinking
    sleep sleeping slept lives living read reading write writing wrote buy buys buying bought sell sold pay paid ask
    asks asked answer answered help helps helped call called show shows showed shown turn turned move moved change
    changed happen happens happened remember forget forgot believe understand understood mean means meant miss missed
    missing leave leaves leaving left join joined follows followed listen hear heard speak spoke sing singing dance
    dancing laugh laughing cry crying smile fight fighting jump jumping hit hits hitting shot shoot shooting build
    building beat beats aim aiming carry carried hello hiya howdy yo sup heya greetings welcome goodbye night nights
    morning mornings evening afternoon thanks thank please congrats congratulations gratz cheers aww aw ooh ooo oof
    yikes damn dang shit fuck fucking crap god gosh jesus jeez geez heck haha hehe hihi hoho lmaoo xdd guy guys dude
    dudes men woman women girl girls boy boys kid kids people person friend friends buddy mate mates family mom mum
    dad brother sister son daughter wife husband day days week weeks weekend month months year years hour hours
    minutes second seconds time times life world thing things stuff way ways place places point points part parts side
    end ending beginning idea ideas question questions problems reason fact word words names number numbers story
    movie movies episode season music sounds picture pictures screen camera keyboard mouse computer phone room house
    door window bed food breakfast lunch dinner coffee tea water beer school class college money price car road street
    town city country head face eye eyes ear ears hands foot feet heart brain body dog dogs cat cats bird fish
    birthday christmas summer spring autumn monday tuesday wednesday thursday friday saturday sunday round rounds
    battle player players enemy enemies gameplay streaming vod vods chatroom two three four five six seven eight nine
    ten hundred thousand million ps4 ps5 gta5 gta6 r6 bf6 fc25 fc26 f1 first third next last blue green yellow black
    white purple brown grey gray mahlzeit respekt wahnsinn bruh verstanden paletti toilette klo krankenhaus nachricht
    nachrichten ergebnis ruhe glück pech ggwp naja tja vs lala blabla farbe farben beides poker w l f oha ohje oje ups
    upsi achso prost bravo applaus chapeau absolut definitiv tatsache sensationell hervorragend exzellent fantastisch
    einwandfrei traumhaft episch spitze klasse krasser krasse krasses heftiger heftige bombe granate katastrophe
    legende legendär ehrenmann ehrenfrau ehrensache held heldin könig königin göttin jawoll läuft gönn gönnung alter
    alta jesses wallah mashallah inshallah habibi lecker unverschämt verdammt verflucht fix safe banger goated goat
    rizz bussin sheesh dayum holy moly legend legendary queen king lucky unlucky wholesome cozy stunning flawless
    deathless hilarious unbelievable underrated overrated nightmare nostalgia madness sadge copium hopium madge poggies
    stonks lulw omegalul top tor jackpot maschine shirt hoodie merch playlist tutorial facecam handcam webcam donation
    donations speedrun speedruns highlight highlights livestream livestreams streamt streamst streamte streamers
    geboostet freestyle freeze freezer laggt spinnt hängt ruckelt hakt fußball schach minecraft fortnite valorant
    overwatch lol apex warzone tarkov genshin zelda pokemon pokémon mario sonic tetris rust diablo skyrim fallout
    cyberpunk witcher hearthstone fifa tekken terraria palworld battlefield dota pubg gta wow sims elden sekiro
    bloodborne starfield destiny halo doom switch playstation xbox nintendo soundtrack outfit frisur brille bart kostüm
    deko hintergrund intro outro timing reaktion grafik atmosphäre stimmung kulisse anime manga interview konzert
    festival podcast premiere weltpremiere weltrekord marathon subathon drops rerun rewatch spoiler karaoke trivia yoga
    headshot ace clap bam boom wuhu yippie halleluja hallelujah prosit elfmeter abseits schachmatt checkmate matchpoint
    karma irre bescheiden notfall vorsicht achtung neuigkeiten respect classic iconic savage gorgeous majestic
    masterpiece speechless awkward yoo letsgo erdbeeren nudeln schnitzel sushi burger kebab gulasch
""".split())
# Regelmäßige Formen, die keine Liste vollständig enthält: gemacht, abgefahren, Verbindung, eigentlich, 20uhr, haha.
ORDINARY_FORM = re.compile(r"""(?:
    [^\W\d_]{0,8}ge(?!t)[^\W\d_]{2,10}(?:t|en) | [^\W\d_]{0,4}(?:ver|zer)[^\W\d_]{2,8}(?:t|en) |
    (?:über|ueber)[^\W\d_]{2,9}(?:t|en) | [^\W\d_]{2,6}en | [^\W\d_]{2,7}ed |
    (?:ab|an|auf|aus|ein|los|mit|nach|raus|rein|vor|weg|weiter|zu)[^\W\d_]{2,8}en |
    [^\W\d_]{2,16}(?:lich|liche|licher|haft|isch|ige|iger|ung|ungen|heit|keit|schaft|weise|iert|ieren) | [^\W\d_]{2,9}ig |
    \d{1,2} | (?:19|20)\d\d | (?:lvl|level|teil|part|runde|round|tag|day|folge|ep|season|act|akt|s|v|x)\d{1,3} |
    \d{1,4}(?:h|min|std|sek|uhr|mal|er|x|k|st|nd|rd|th|fps|p|gb|euro) |
    [haeijk]{4,} | x+d+ | l+o+l+ )(?<!bet)(?<!bot)(?<!shop)""", re.X)
STRETCHED = re.compile(r"([^\W\d_])\1{2,}")

PROTOCOL = re.compile(r"https?://|(?<!\w)www\.\w")
# Ohne Rücksprünge (++), damit auch sehr lange Texte sofort geprüft sind.
HOST = re.compile(r"(?<![\w-])[\w-]++(?:\.[\w-]++)++")
ENDING = re.compile(r"[a-z]{2,24}")
WORD_BEFORE = re.compile(r"([@.]?)(\w+)\s\Z")
# Kurze Smileys und Erwähnungen führen den Satz nicht fort.
WORD_AFTER = re.compile(r"(?<!@)\b\w\w")
PATH = re.compile(r"[/\\][^\s/\\]|:\d{2,5}(?!\d)|\?[\w-]+=|#\w")
# „gut gespielt.gg/wp“, „1.Liga/2.Liga“, „gut.so:30 min“ und „gut.so#blessed“ sind keine Pfade.
SPOKEN_PATH = re.compile(r"[/\\](?:(?:\d{1,2}|dr|prof|st|mr|mrs|ms)\.)?([^\W\d_]++)(?![\w/\\-]|\.\w|[?&][\w-]+=)|:\d\d(?!\d)|#\w")


def ordinary(word: str) -> bool:
    return any(candidate in ORDINARY_WORDS or ORDINARY_FORM.fullmatch(candidate) for candidate in
               {word, STRETCHED.sub(r"\1", word), STRETCHED.sub(r"\1\1", word)})


def spoken_path(text: str, end: int, name: str, ending: str, short: bool) -> bool:
    """Kein Pfad, sondern ein Schrägstrich zwischen zwei Wörtern."""
    path = SPOKEN_PATH.match(text, end)
    if not path:
        return False
    # Kurzlinks aus zwei Wörtern: gg.gg/…, about.me/…
    if ending == "me" or name == ending:
        return False
    short = short or name in TITLES or name.isdigit() and len(name) < 3
    if ending == "gg":
        return path[1] in {"wp", "ez"} and (short or ordinary(name))
    return short or not name.isdigit() and ordinary(name) and ordinary(ending) and (not path[1] or ordinary(path[1]))


def promoted(name: str) -> bool:
    """Ein Bindestrich spricht für eine Adresse, außer er verbindet gewöhnliche Wörter wie in „T-Shirt“."""
    parts = name.split("-")
    return bool(PROMOTION.search(name)) or len(parts) > 1 and not all(len(part) == 1 or ordinary(part) for part in parts)


def has_link(text: str) -> bool:
    """Erwartet normalisierten Text. Die Regel steht für Streamer in docs/twitch-chat.md."""
    if PROTOCOL.search(text):
        return True
    doubtful = False
    for match in HOST.finditer(text):
        labels = [label.strip("-_") for label in match[0].split(".")]
        after_apostrophe = text[max(0, match.start() - 1):match.start()] in {"'", "’", "`", "´"}
        for index in range(1, len(labels)):
            name, ending = labels[index - 1], labels[index]
            if not name or not ENDING.fullmatch(ending):
                continue
            last = index == len(labels) - 1
            # Abkürzungen wie „z.B.“ und Reste wie „that's.“ sind kein Name.
            short = (len(name) == len(labels[index - 2]) == 1 if index > 1 else
                     after_apostrophe and name in {"s", "t", "m", "d", "re", "ll", "ve"})
            word = ending in SITE_ENDINGS or ending in WORD_ENDINGS or ending in ENGLISH_ENDINGS
            if last and PATH.match(text, match.end()):
                if ending in ADDRESS_ENDINGS or word or not spoken_path(text, match.end(), name, ending, short):
                    return True
            elif ending in ADDRESS_ENDINGS:
                if not (short or name.isdigit() and len(name) < 3 or f"{name}.{ending}" in PRODUCTS):
                    return True
            elif word and not short:
                before = WORD_BEFORE.search(text, max(0, match.start() - 40), match.start()) if index == 1 else None
                # Nach einer Erwähnung, einem Gruß oder einer weiteren Adresse beginnt die Nachricht erst.
                previous = before[2] if before and not before[1] and before[2] not in GREETINGS else ""
                pointed = not previous or previous in POINTERS
                at_end = last and not WORD_AFTER.search(text, match.end())
                alone = index == 1 and not previous and at_end
                site = ending in SITE_ENDINGS
                if ordinary(name):
                    if alone and site:
                        return True
                elif ending in ENGLISH_ENDINGS:
                    if not (last and ENGLISH_NEXT.match(text, match.end())):
                        return True
                elif site or name not in FAMILIAR or alone:
                    # „online“ und „info“ sind selten ganz allein der letzte Satz.
                    if promoted(name) or pointed and site or at_end and (pointed or site or ending in {"online", "info"}):
                        return True
                    # Vermutlich ein fehlendes Leerzeichen, außer die Nachricht wirbt für etwas.
                    doubtful = True
    return doubtful and bool(ADVERTISING.search(text))
