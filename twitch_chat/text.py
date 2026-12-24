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
    com net org de ch li lu eu uk nl pl dk ru ua tv io co cc ly biz xyz pw tk ws cn jp br su cyou sbs cfd
""".split())
# Zwar Wörter, aber häufige Endungen von Webseiten: Nur ein gewöhnliches Wort davor spricht für einen Satz.
SITE_ENDINGS = frozenset("app dev shop store site website club click casino cz".split())
ONLINE_ENDINGS = frozenset("online info fr".split())
# „look.at this“ und „nice.to meet you“ gegen „orf.at“ und „bs.to“. Diese Wendungen verraten den Satz auch
# hinter einem unbekannten Wort.
ENGLISH_ENDINGS = frozenset({"at", "to"})
ENGLISH_NEXT = re.compile(r"\s(?:least|once|this point|the (?:end|moment|same time)|be (?:honest|fair|clear|sure|exact))\b")
NAME_ENDINGS = SITE_ENDINGS | ONLINE_ENDINGS | ENGLISH_ENDINGS
# Bei Spam beliebte Endungen, die oft auch das nächste Wort sind: „bestviewers.live“ ist eine Adresse,
# „danke Kevin.top stream“ nur ein fehlendes Leerzeichen. Hier zählt, was drum herum steht.
RARE_ENDINGS = frozenset("bet porn sex icu".split())
WORD_ENDINGS = RARE_ENDINGS | frozenset("""
    live top pro link vip fun ai win space world life today buzz monster tech cam webcam poker xxx
""".split())
# „hey Kevin.bet you can't do that“
BET_NEXT = re.compile(r"\s(?:you|u|he|she|it|they|we|i|that|this|your|my|his|her|nobody|on (?:it|that|this|me|you|him|her|us))\b")
LISTED_ENDINGS = ADDRESS_ENDINGS | NAME_ENDINGS | WORD_ENDINGS
# Diese zählen mit Port oder Parameter. Bei allen übrigen ist „main.py:42“ eher eine Datei mit Zeilennummer.
PATH_ENDINGS = LISTED_ENDINGS | frozenset("gg me so it es be us ca fm gl la gift gifts promo stream games".split())

# Programme und Techniken, von denen im Chat ohne Link die Rede ist.
PRODUCTS = frozenset({"asp.net", "ado.net", "vb.net", "battle.net", "paint.net"})
TITLES = frozenset({"dr", "prof", "mr", "mrs", "ms", "hr", "st"})
# Mitten im Satz ist ein unbekanntes Wort vor „.live“ meist nur ein Wort. Nach diesen folgt eher eine Adresse.
POINTERS = frozenset("""
    hier mal bio kanal channel kennt kennst siehe besuch besuche besucht check checke checkt schau schaut guck guckt
    klick klicke klickt click domain seite website webseite link url adresse heißt heisst visit out called
""".split())
# „komm auf nezuna.live“, aber nicht „freu mich auf Hamburg.live“: Nach diesen nur, wenn jemand gelockt wird.
PREPOSITIONS = frozenset("auf bei unter über ueber zu via at on to by".split())
INVITING = re.compile(r"\b(?:schau\w*|guckt?|geht?|kommt?|folg\w*|melde?t?|besuch\w*|check\w*|klick\w*|click|go|come|watch|"
                      r"follow)\b")
# Nach einem Gruß beginnt die eigentliche Nachricht erst.
GREETINGS = """
    hey hi hai hello hallo hallöchen moin servus huhu heyho hiya yo leute guys chat zusammen all everyone everybody streamer dear
""".split()
# So heißen Seiten, die im Twitch-Chat beworben werden, auch mitten im Satz.
PROMOTION = re.compile(r"viewer|follow|boost|skins|csgo|smm|promo|gratis|cheap|free|crypto|girls|nudes|porn|flirt|(?<!s)sex")
# Nach „geh auf“ genügt weniger; „kurz vor Streamende.top war das“ ist dagegen nur ein Satz. Vierstellig ist eher ein Jahrgang.
BRAND = re.compile(rf"{PROMOTION.pattern}|stream|twitch|^view|bet(?:\d|$)|(?<!\d)\d{{3}}(?!\d)")
# Werbung nennt Angebot und Ware zusammen: „cheap viewers“, „free csgo skins“, „viewer kaufen“. Weiter auseinander ist es ein
# gewöhnlicher Satz: „the best game, 20 viewer“. „mehr viewer“ sagt man auch ohne Werbung.
GOODS = (r"(?:viewer[ns]?|follower[ns]?|zuschauer|primes?|skins|spins|nitro|v.?bucks|robux|(?:chat ?|view )?bots?|bonus|"
         r"money|geld|boosting|nudes)")
CHEAP = r"(?:cheap\w*|free|gratis|kostenlos\w*|billig\w*|günstig\w*)"
PRICE = r"(?:\d{1,6} ?(?:euro|dollar|usd|[€$])|[€$] ?\d{1,6})(?!\w)"
PITCH = (rf"(?:\b(?:{CHEAP}|buy|claim|grab|sell|win|earn|real|echte|kauf\w*|gewinne|verdiene?)(?:\s\w+)?\s{GOODS}\b|"
         rf"\b{GOODS}\s(?:{CHEAP}|kaufen|for free)\b|\bbest\s(?:viewers|followers|primes)\b|{PRICE}\s(?:{CHEAP}|bonus)\b|"
         r"\b(?:\w+\s)?(?:boosting|nudes)\b)")
OFFER_WORD = re.compile(rf"{GOODS}|{CHEAP}")
OFFERED = re.compile(rf"\b(?:{GOODS}|{CHEAP})\b")
# Vor der Adresse: „cheap viewers on …“, „real viewers, real followers: …“
OFFER_BEFORE = re.compile(rf"(?:{PITCH}|\b(?:more|get|want|mehr)(?: more)? {GOODS}\b)"
                          rf"(?:,?\s(?:and|und|&|{GOODS}|{CHEAP}|kaufen|fast|now|jetzt|gibts|for your \w+|für deinen \w+)\b)*"
                          r"(?P<lead>\s?[:|>→?!-](?:\s(?:go|try|use))?|"
                          r"\s(?:on|at|auf|bei|via|from|von|with|mit|by|unter|here|hier):?)?[\s*]*\Z")
OFFER_START = re.compile(r"(?:[,.;:!?-]\s|^)\Z")
# Dahinter geht es nach einer Adresse so weiter, nach „Kevin.top“ eher mit „stream“ oder „content“.
GOES_ON = re.compile(r"(?![?(\[]|\s?=)\s?(?:[^\w\s]|(?:and|und|or|oder|now|jetzt|today|heute|for|für|before|bevor|every|daily|täglich|no|"
                     r"ohne|without|with|mit|to|um|try|has|hat|gives|gibts?|get|holt?|bekommst|kriegst|kauf\w*|bestell\w*|buy|offers|sells|the|your|live)\b)")
# Hinter der Adresse: „nezuna.fun is the best“, „nezuna.top - cheap viewers“, „nezuna.live für 5 euro“
AFTER = (r"(?:\s?[^\w\s@])?\s(?:(?:is|ist|are|sind|has|hat|gives?|gibts?|offers|bietet|sells|verkauft|get|bekommst|kriegst|you|du|for|für|"
         r"with|mit|the|so|super|very|sehr|really|echt|mega|nur|only)\s){0,4}")
OFFER_AFTER = re.compile(rf"{AFTER}(?:{CHEAP}(?!\sto\b)|bestell\w*|bonus|rabatt|discount|giveaway|earn|the best|{PRICE})(?!\w)")
PITCH_AFTER = re.compile(rf"{AFTER}(?:\d{{1,6}}\s)?{PITCH}")
# „auf nezuna.fun gibts viewer“
GOODS_AFTER = re.compile(rf"\s(?:gibts?|bekommst|kriegst|you|get|has|hat|sells|verkauft)\s(?:\w+\s){{0,2}}{GOODS}\b")
# Bekannte Namen, von denen im Chat ständig die Rede ist. Ganz allein ist „twitch.live“ trotzdem eine Adresse.
FAMILIAR = frozenset("""
    twitch twitchcon youtube yt discord steam instagram insta tiktok netflix spotify amazon paypal facebook twitter reddit
    snapchat whatsapp google chatgpt roblox cs2 csgo kick
""".split())
# Spiele, Namen und Spielstände mit Ziffern: bg3, luna99, 1v5, 2-0.
SHORT_NAME = re.compile(r"[^\W\d_]{2,4}\d{1,2}")
VERSUS = re.compile(r"\d{1,2}[v-]\d{1,2}")
# „um 8.online“, „20uhr.online“, „seit 2019.online“
CLOCK = re.compile(r"(?:\d{1,2}|(?:19|20)\d\d)(?:h|min|mins|std|sek|uhr)?")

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
    abo account adresse akku aktion alarm alltag angebot angst anruf anfänger arzt aufgabe ausland ausrede auswahl
    automat bahnhof balkon baum bericht beruf besuch betrag betrug beweis brücke büro charakter couch dach datei
    datum decke deutschland dienst dusche ecke einkauf entwickler ergebnisse europa experte fahrer fahrt fan fans
    feind fell festplatte finger firma fisch flug flughafen frankreich friseur führerschein gang gast gebäude gefahr
    gefühl gegend geräusch geschichte geschmack gespräch gewitter grafikkarte grenze größe hals hilfe himmel hitze
    hochzeit hof holz imbiss insel inventar kabel kalender kampf karte kasse keller kirche klinik kommentar
    kommentare kontakt kontrolle kopfhörer koop kraft kreis krieg kühlschrank kunde kurs lager land laune lohn
    lüfter lust mainboard markt mathe mauer meer menge mensch miete modus motor motorrad nachbar nachbarn nachteil
    netz netzteil netzwerk notiz nummer ordner ort österreich papier parkplatz patient polizei pool portion
    praktikum profil programm projekt prozent prozessor radio raum regal regel regeln reihe rekord restaurant saft
    saison schicht schiff schlag schlange schlüssel schmerzen schnitt schnupfen schrank schritt schublade schulter
    schüler schweiz seele sicht skript speicher spiegel spielplatz spielstand sport staat stadion station stau staub
    stein steuern stimme strand strecke stress strom stück studio studium stufe sturm sucht suppe system systeme
    szene tal tankstelle tante tanz taste teller termin termine test text theater titel topf training traum träume
    treiber treppe turm umfrage umzug unfall unterricht unterschied vergleich verkauf verkehr version vertrag
    vorschlag vorteil wahl wald wand wäsche wecker welle werkstatt wiese wohnzimmer wolke wunder wunsch wut zahn
    zahnarzt zaun zentrum zettel ziel ziele zucker zufall zukunft zunge berlin hamburg köln aktiv aktuell bekannt
    beliebt bequem berühmt bitter blind breit direkt dünn dick einsam endlos extrem fair fett flach fremd ganze
    geheim gleiche hart intelligent kreativ krumm locker negativ offiziell positiv privat professionell rund satt
    scharf schüchtern selbst spontan steil stolz streng taub treu übel umsonst unsichtbar unterwegs weich weit
    zuletzt age airport apartment area army article attack attention average background balance basement bathroom
    battery birthdays board breath bridge budget business captain case category chair challenge chance chapter
    character characters choice church circle comment comments competition connection corner cost couple course
    cousin damage danger date deal death decision desk detail details difference director doctor driver edge effort
    emotion engine error errors event events exam experience expert farm fault favorite favourite fear
    feature features feedback field file files final flight floor forest friendship fridge future garage goal goals
    grandma grandpa grass ground group health heat hill history holiday homework hospital idiot image impact
    information issue issues item items joke jokes journey knee ladder lake language law legs lesson letter library
    lie lights limit line list location manager math matter meal meaning meeting member members memory menu message
    messages middle mind mistake mistakes mood mountain neck neighbor network noise nose note notes office opinion
    option options order page pain parents park parking path patience pattern performance piece plane plans police
    position present president pressure process program progress project quarter queue rate reaction recipe record
    reset respawn result results reward ring river role roof rule rules schedule score screenshot script seat
    section servers service setting settings shape shoulder shower sign signal size skin sky smoke snow soldier
    speaker spell spot stage stairs state step steps stomach storm strategy strength student students suit table
    talent target task tasks teacher teammate teammates teamfight temperature term throat title topic touch train
    trash trip trouble truck truth uncle university upgrade user users vacation view village voice volume wall
    warning wave weapon weapons weather wedding weight winner worker worry able active actual afraid ago ahead
    available aware basic brave calm careful certain comfortable common complete complex correct cruel curious
    current daily dangerous deep double drunk dry dull eager empty entire equal exact excellent expensive extra
    extreme fake familiar famous fat flat foreign friendly full generous gentle guilty healthy heavy helpful hungry
    innocent intense jealous lazy legal lonely loose lower massive medical minor modern nervous neutral noisy
    official opposite original painful pass peaceful personal physical plain pleasant polite poor popular positive
    powerful practical previous professional proper proud public random realistic recent regular reliable
    responsible rough rude secret selfish sensitive separate shy silent silly similar single skinny sleepy slight
    smooth social soft solid sore sour specific spicy strict strong stuck suspicious tall thick thin thirsty tight
    tough toxic traditional tragic ugly unable unhappy unknown unusual upset useful useless usual various violent
    visible weak wet whole wide willing wise worth
    mid peak key keys whatever whenever wherever agree agrees agreed verein kinder schlafenszeit
    karten monaten jungen straßen schulen blumen flaschen taschen nasen hosen seiten welten firmen kunden hunden tieren familien boden magen
    schatten frieden haufen hafen ofen knochen kasten rasen tasten daten noten pausen szenen rollen klassen türen treppen lampen bohnen tomaten
    kartoffeln eiern kindern schwestern brüdern männern büchern bildern wörtern fehlern gegnern spielern zimmern fenstern federn schultern
    muskeln titeln artikeln kugeln fingern wahlen brötchen bisschen grenzen massen mengen preisen problemen systemen meistens wenigsten
    zweiten dritten größten neuesten ältesten einzelnen anderen beiden manchen solchen innen außen besoffen zufrieden besonders gebeten
    gewinnen verlieren geupdatet gedownloadet weiß hält rät gilt lädt müde schläfrig
""".split())
# Dazu gebeugt: lustige, lustiger, lustiges …
ORDINARY_WORDS |= {adjective + ending for ending in ("", "e", "em", "en", "er", "es") for adjective in """
    abhängig albern anfällig artig beliebig billig bissig blutig dreckig durstig dürftig eifrig eilig eindeutig einig einmalig einzig
    eisig eklig endgültig ewig fähig farbig fertig fettig flauschig fleißig flüssig freiwillig geduldig geizig giftig gierig
    gleichzeitig gläubig günstig häufig heftig heilig hitzig hungrig knackig klebrig knusprig kräftig künftig langweilig lästig
    lebendig ledig lustig mächtig matschig merkwürdig mutig neblig neugierig niedrig nötig notwendig peinlich rechtzeitig
    regelmäßig richtig riesig ruhig rutschig saftig salzig schattig schuldig schwierig selbstständig selbständig sonnig sonstig
    spaßig ständig staubig stickig traurig übrig ungeduldig ungültig unruhig unschuldig unwichtig üppig verdächtig vernünftig
    völlig vollständig vorläufig vorsichtig wenig wichtig windig winzig witzig wolkig würdig wütend zufällig zuständig
""".casefold().split()}
# played, playing, plays; stopped; tried
ORDINARY_WORDS |= {base + ending for verb in """
    accept add admit agree allow amaze annoy answer appear argue arrive ask attack avoid ban beg behave believe belong block
    blow bore bother break breathe bring build bump burn call camp cancel carry catch cause celebrate change charge chase
    cheat check cheer chill choose clap clean clear climb close collect compare complain confuse connect consider continue
    control convince cook cool count cover crack crash create cry cure damage dance decide defend delay delete depend
    describe deserve destroy die disappoint disconnect discover discuss disgust dodge doubt drag dream drink drive drop dry
    eat edit embarrass end enjoy escape excite exhaust expect explain explode fail fall farm feed feel fight fill find
    finish fix flash fly follow force forget forgive freeze frustrate gank get glitch grind grow guess hack happen hate heal
    hear hide hinge hit hold hope hurt ignore imagine impress improve include increase insult interest invite join joke jump
    keep kick kid kill kiss knock lag laugh launch lean learn leave lie like listen live load look lose love manage mark
    marry matter mention mess miss move mute need nerf notice open own pack park pass patch pause pick plan play practice
    pray prefer prepare press pretend promise prove pull pump punch push quit rain reach read realize receive recommend
    record refuse relax reload remember remove rename repeat replace reply report rescue respawn respect restart rob rock
    ruin rush satisfy save say scam scare scream search seem send shake share shock shoot shout show shut sing sit skip slap
    sleep slow smash smell smile smoke snow solve sound speak spoil spread stand start starve stay steal stop stress
    struggle stuck study stun subscribe suck suffer suggest support suppose surprise survive swear swim switch talk taste
    teach tease terrify test thank think throw tilt tire toast touch train trash travel treat troll trust try turn type
    understand unhinge unlock update upset use vote wait walk want warn wash waste watch wear whisper wipe wish wonder work
    worry write yell
""".split() for base, endings in [
        (verb[:-1], ("ed", "es", "ing")) if verb[-1] == "e" else
        (verb[:-1], ("ied", "ies", "ying")) if re.search(r"[^aeou]y$", verb) else
        # Kurzer Vokal vor einem einzelnen Konsonanten: stop, stopped
        (verb + verb[-1], ("ed", "ing")) if re.fullmatch(r"[^aeiou]*[aeiou][bdglmnpt]", verb) else
        (verb, ("ed", "s", "ing"))] for ending in endings}
# Gebeugte Formen echter Verben und Adjektive: abgestürzt, verbuggt, zocken, wichtige, cooked. Der Form allein ist nicht
# zu trauen: „spinbig“, „slotozen“ und „gemslot“ sehen auch so aus und sind doch erfundene Seitennamen.
GERMAN_VERBS = """
    acht add angel arbeit arsch atm back baller band bann bastel bau beiß beschäftig besser beweg bieg biet bind biss bleib
    blick blieb blinz blitz blüh bog bohr bot brach brann brauch brech brenn brich bring broch brüll buch buff bugg bund
    bürst camp chatt cheat check chill crash dach dank dauer deck denk dien dorb drang dreh droh drung dräng drück duck
    dusch dünst ehr eil entscheid erb erlaub ess fahn fahr fall fand fang farm fass fehl feier fessel feuer filter find
    flamm flieg flog fluch flüster folg forder frag fress freu frier friss fror fummel fund funk fähr fäll fälsch fäng
    förder fühl füll fürcht fütter gaff gammel gang geb gegn geh gess gewöhn gib gieß ging giss glaub gleich glich goss grab
    greif griff grill grins größer gründ grüß guck gähn gönn hab hack half halt handel hang hass heil heirat heiz helf hetz
    heul hielt hilf hinder hing hoff hol holf humpel hust häng hör hüpf impf inner interess irr iss jag jammer join joinn
    jubel juck kam kann kapier kapitulier kapp kassier kauf kehr keif kenn kicher kick kiff kill klang klapp klatsch klau
    kleb kleid kleiner klemm kletter klick kling klingel klopf klung klär knack knall knick knips knot knutsch koch kokel
    komm komplimentier konn konter kost kotz krach kratz kreisch kreuz kriech krieg kuschel kält kämpf könn kümmer kündig
    kürz küss lach lad lager lagg land langweil las lass lauf lausch leb leck ledig leer leg lehn lehr leid leidig leih
    leist lenk lern les letz leucht level lieb lief liefer lieg lieh lier lies ließ lob lock log lor lud läss läster läuf
    lös lösch lüft lüg mach mal mampf mecker meid mein meld merk miet misch mix mobb moch modd motz murmel muss mut mäh mögl
    münz müss nahm nann nasch neck nehm nenn nerf nerv nick nieß nimm nomm nutz näh obacht pack paddel park pass pausier
    peil penn pfeif pfiff pfleg pfusch ping plag plan plapper platz plauder plünder polier prahl prall predig prüf pump pups
    putz puzzel quatsch quäl raid rann rapp rasch raschel rast rat rauch rechn red reg regel regn reib reich reim reis reiz
    reiß renn rett richt rieb riech rief riet riss ritz roch rubbel ruf ruh rutsch räch rätsel räum rück rüst rüttel sabber
    sag sah sammel sand sauf saug saß schad schaff schalt schau schaufel schaukel scheid scheiter schenk schick schieb
    schied schieß schimmel schimpf schlaf schlag schlechter schleich schleif schlender schlepp schleuder schlich schlief
    schließ schliff schloss schluck schlug schläf schläg schlürf schmatz schmeck schmeiß schmelz schmilz schmiss schmoll
    schmolz schmuggel schnapp schnarch schnauf schnei schneid schnief schnitt schnüff schnüffel schob schock schoss schraub
    schrei schreib schrie schrieb schrumpf schubs schuldig schummel schunkel schwand schwank schweb schweig schwenk schwer
    schwieg schwimm schwind schwitz schwomm schwor schwund schwänz schwärm schwör schädig schäl schäm schärf schüttel schütz
    seh send sess setz seufz sieg sieh sing sink sitz skipp sorg spar spawn spend sperr spieg spiegel spiel spinn spott
    sprach sprang sprech sprich spring sproch sprung sprüh spuck spuk spät spül spür stach stammel stampf stand stapel start
    stauch staun steck steh steig stell sterb steuer stich stieg stift stimm stink stirb stoch stolper stopf stopp storb
    stoß strahl stream streich streif streik streit streu strich strick stritt stärk stätig stöhn stör stöß stürm stürz
    stütz such summ sung sunk surf säg säuf tank tanz tauch taug taumel tausch teidig teil test tipp tob tracht traf trag
    trampel trank trapp trat trau trauer treff treib trenn tret trieb triff trink trockn troff troll tropf trug trunk träg
    träum trödel tröst täusch töpfer töt verarsch wach wachs wackel wag wand wander warf wart wasch wechsel weck weiger weih
    wein weis welk wend werd werf wickel wieg wies wink winsel wirb wirbel wirf wirk wirr wisch wog wohn woll wollt wonn
    word worf wunder wurd wuss wächs wäg wähl wälz wärm wäsch wässer wöhn wühl wünsch würfel würg würz zahl zapf zauber
    zeichn zeig zerleg zerr zeug zicht zieh ziel zier zirp zisch zitier zitter zock zoff zog zuck zwang zweifel zwick zwing
    zwitscher zwung zähl zöger zück zünd änder ärger öffentlich öffn üb überleg übertreib
""".casefold().split()
GERMAN_FORM = re.compile(rf"""
    (?:ab|an|auf|aus|bei|da|durch|ein|fest|(?:her|hin)(?:auf|aus|ein|unter)?|hoch|kaputt|los|mit|nach|raus|rein|rüber|rum|runter|teil|
       um|vor|vorbei|weg|weiter|wieder|zu|zurück|zusammen)?
    (?:ge|zu)?(?:be|ent|er|miss|über|unter|ver|zer)?(?:{"|".join(GERMAN_VERBS)})(?:e|e?n|e?st|t|ten?|(?<=[dtn])et(?:en?)?) |
    [^\W\d_]{{3,16}}(?:(?:lich|isch|haft)(?:e[mnrs]?)?|(?:ung|heit|keit|schaft)(?:en)?|weise|iert|ieren)(?<!samsung)""", re.X)
# Was nur wie ein Wort aussieht, dazu Zahlen und Gelächter: gecarried, Lasagnen, 20uhr, haha. Das genügt vor „.live“ oder
# „.top“, wo ein fehlendes Leerzeichen häufiger ist als eine Adresse.
ORDINARY_FORM = re.compile(r"""(?:
    (?:ab|an|auf|aus|bei|durch|ein|fest|her|hin|hoch|los|mit|nach|raus|rein|rum|runter|um|un|vor|weg|weiter|zu|zurück)?
        (?:ge(?!t)|ver|zer)[^\W\d_]{2,10}(?:t|en) |
    (?:über|ueber)[^\W\d_]{2,9}(?:t|en) | [^\W\d_]{2,6}en | [^\W\d_]{2,7}e[rl]n | [^\W\d_]{1,8}[^\W\d_e]ed |
    (?:ab|an|auf|aus|ein|los|mit|nach|raus|rein|vor|weg|weiter|zu)[^\W\d_]{2,8}en |
    [^\W\d_]{2,16}(?:lich|liche|licher|haft|isch|ige|iger|ung|ungen|heit|keit|schaft|weise|iert|ieren) | [^\W\d_]{2,9}ig |
    \d{1,2} | (?:19|20)\d\d | (?:lvl|level|teil|part|runde|round|tag|day|folge|ep|season|act|akt|top|s|v|x)\d{1,3} |
    \d{1,4}(?:h|m|s|min|mins|sec|std|sek|uhr|mal|er|te|ter|x|k|st|nd|rd|th|d|hz|hp|km|fps|p|gb|euro) |
    [haeijk]{4,} | x+d+ | l+o+l+ )
    (?<!bet)(?<!bot)(?<!shop)(?<!haven)(?<!heaven)(?<!garden)(?<!kitchen)(?<!queen)(?<!green)(?<!screen)(?<!token)(?<!tiger)
    (?<!prestige)(?<!samsung)""", re.X)
STRETCHED = re.compile(r"([^\W\d_])\1{2,}")

PROTOCOL = re.compile(r"https?://|(?<!\w)www\.\w")
# Ohne Rücksprünge (++), damit auch sehr lange Texte sofort geprüft sind.
HOST = re.compile(r"(?<![\w-])[\w-]++(?:\.[\w-]++)++")
ENDING = re.compile(r"[a-z]{2,24}")
WORD_BEFORE = re.compile(r"(@?)(\w+)([^\w@]+)\Z")
# Erwähnungen, Grüße und weitere Adressen am Anfang: Dahinter beginnt die Nachricht erst.
OPENING = re.compile(rf"(?:(?<![\w-])[\w-]++(?:\.[\w-]++)++|(?:{'|'.join(GREETINGS)})(?!\w)|@\w*+|[^\w@])*+")
APOSTROPHE = re.compile(r"\w['’`´]\Z")
# Kurze Smileys und Erwähnungen führen den Satz nicht fort.
WORD_AFTER = re.compile(r"(?<!@)\b\w\w")
# Eine Frage, ein Aufruf oder eine Zuweisung: „mauspad.link?“, „game.win()“, „rect.top = 5“.
NO_ADDRESS = re.compile(r"[?(\[]|\s?[-+*/]?=")
# „\o/“ ist kein Pfad, sondern jemand mit erhobenen Armen.
PATH = re.compile(r"(?!\\o/)[/\\][^\s/\\]")
PARAMETER = re.compile(r":(?:80|443|\d{4,5})(?![\w%])|\?[\w-]+=")
# „gut gespielt.gg/wp“ und „1.Liga/2.Liga“ sind keine Pfade.
SPOKEN_PATH = re.compile(r"[/\\](?:(?:\d{1,2}|dr|prof|st|mr|mrs|ms)\.)?([^\W\d_]++)(?![\w/\\-]|\.\w|[?&][\w-]+=)")

# Werbung lässt vor der Endung oft eine Lücke: „streamboo .com ( remove the space )“. „.net“ ist auch eine Technik.
SPACED = re.compile(r"(?<![\w@.-])([\w-]++)(?:\s\.([a-z]{2,24})|\s?\.\s(com|org|xyz|ru))(?![\w-])")
SPACE_HINT = re.compile(r"\b(?:(?:remove|delete|without)\s(?:the\s)?spaces?|ohne\s(?:das\s|die\s)?leerzeichen|"
                        r"leerzeichen\s(?:weg|raus|entfernen|löschen))\b")


def spellings(word: str) -> set[str]:
    """„guuuut“ und „Bettt“ auch so, wie sie eigentlich geschrieben werden."""
    return {word, STRETCHED.sub(r"\1", word), STRETCHED.sub(r"\1\1", word)}


def plain_word(name: str) -> bool:
    """Nur echte Wörter: „spinbig“, „1000x“, „4k“ und „24“ sind vor „.casino“ oder „.to“ eher ein Seitenname."""
    return any(candidate in ORDINARY_WORDS or GERMAN_FORM.fullmatch(candidate) for candidate in spellings(name))


def ordinary(word: str) -> bool:
    """Ein gewöhnliches Wort oder etwas, das so aussieht."""
    return plain_word(word) or any(ORDINARY_FORM.fullmatch(candidate) for candidate in spellings(word))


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
    return short or not name.isdigit() and ordinary(name) and ordinary(ending) and ordinary(path[1])


def everyday(name: str, ending: str, alone: bool) -> bool:
    """Vor einer Endung wie „.live“ keine Adresse: „T-Shirt“, „1v5“, „luna_99“, mitten im Satz auch „Youtube“."""
    if ordinary(name) or "_" in name or VERSUS.fullmatch(name):
        return True
    if name in FAMILIAR:
        return not alone or ending == "link"
    if OFFER_WORD.fullmatch(name):
        return not alone
    parts = name.split("-")
    return len(parts) > 1 and all(len(part) == 1 or ordinary(part) for part in parts) and not BRAND.search(name)


def pitched(text: str, start: int, end: int, opening: int) -> bool:
    """Steht direkt vor oder hinter der Adresse ein Angebot?"""
    if PITCH_AFTER.match(text, end):
        return True
    offer = OFFER_BEFORE.search(text, max(0, start - 80), start)
    # „danke für die gratis skins Kevin.top“: Ohne Überleitung muss der Satz mit dem Angebot anfangen.
    return bool(offer and (offer["lead"] or offer.start() <= opening or OFFER_START.search(text, max(0, offer.start() - 2), offer.start()))
                and (not WORD_AFTER.search(text, end) or GOES_ON.match(text, end)))


def spaced_address(text: str, opening: int) -> bool:
    """Eine Lücke vor der Endung zählt nur bei eindeutiger Werbung: „ich mag .com domains“ ist keine."""
    hint = SPACE_HINT.search(text)
    if not (hint or "visit " in text or OFFERED.search(text)):
        return False
    for match in SPACED.finditer(text):
        name, ending = match[1], match[2] or match[3]
        if ordinary(name) or name in {"space", "spaces", "leerzeichen"}:
            continue
        if hint:
            if ending in PATH_ENDINGS:
                return True
            continue
        # Von „.net“ und von Spielen wie „agar .io“ ist auch sonst die Rede.
        if ending not in ADDRESS_ENDINGS or ending in {"net", "io"} or name in FAMILIAR or OFFER_WORD.fullmatch(name):
            continue
        visit = text.startswith("visit ", max(0, match.start() - 6))
        if visit and (not WORD_AFTER.search(text, match.end()) or GOES_ON.match(text, match.end())) or (
                pitched(text, match.start(), match.end(), opening)):
            return True
    return False


def has_link(text: str) -> bool:
    """Erwartet normalisierten Text. Die Regel steht für Streamer in docs/twitch-chat.md."""
    opening = OPENING.match(text).end()
    if PROTOCOL.search(text) or spaced_address(text, opening):
        return True
    inviting, offered = bool(INVITING.search(text)), bool(OFFERED.search(text))
    for match in HOST.finditer(text):
        labels = [label.strip("-_") for label in match[0].split(".")]
        after_apostrophe = APOSTROPHE.search(text, max(0, match.start() - 2), match.start())
        for index in range(1, len(labels)):
            name, ending = labels[index - 1], labels[index]
            if not name or not ENDING.fullmatch(ending):
                continue
            last = index == len(labels) - 1
            # Abkürzungen wie „z.B.“ und Reste wie „that's.“ sind kein Name.
            short = (len(name) == len(labels[index - 2]) == 1 if index > 1 else
                     bool(after_apostrophe) and name in {"s", "t", "m", "d", "re", "ll", "ve"})
            if last:
                path = PATH.match(text, match.end())
                # „log.txt\n“ und „C:\max.muster\save“ stammen aus Programmen.
                if path and (ending in LISTED_ENDINGS or (path[0][0] == "/" or ending in PATH_ENDINGS) and
                             not spoken_path(text, match.end(), name, ending, short)):
                    return True
                if ending in PATH_ENDINGS and PARAMETER.match(text, match.end()):
                    return True
                if ending == "gg" and text[match.end():match.end() + 1] == "#" and not ordinary(name):
                    return True
            if short or ending not in LISTED_ENDINGS:
                continue
            if ending in ADDRESS_ENDINGS:
                if not (name.isdigit() and len(name) < 3 or f"{name}.{ending}" in PRODUCTS):
                    return True
                continue
            before = WORD_BEFORE.search(text, max(0, match.start() - 40), match.start())
            previous = before[2] if before and not before[1] else ""
            starts = match.start() <= opening
            at_end = last and not WORD_AFTER.search(text, match.end())
            alone = index == 1 and starts and at_end
            introduced = previous in POINTERS or previous in PREPOSITIONS
            if ending in SITE_ENDINGS:
                if alone or not plain_word(name):
                    return True
            elif ending in ENGLISH_ENDINGS:
                # „look.at“ und „nice.to“ brauchen eine Fortsetzung.
                if at_end or not plain_word(name) and not (last and ENGLISH_NEXT.match(text, match.end())):
                    return True
            elif ending in ONLINE_ENDINGS:
                # „steht im discord.info findest du dort“
                if not (plain_word(name) or CLOCK.fullmatch(name) or name == "discord" and previous and not introduced):
                    return True
            elif not (everyday(name, ending, alone) or not alone and SHORT_NAME.fullmatch(name)):
                end = match.end()
                promoted = PROMOTION.search(name)
                # „danke @Kevin.top“: Hinter einem @ steht ein Twitch-Name.
                if index == 1 and not promoted and match.start() and text[match.start() - 1] == "@":
                    continue
                goes_on = at_end and not NO_ADDRESS.match(text, end) or last and GOES_ON.match(text, end)
                called = previous in POINTERS or introduced and inviting
                # Nach „!“ und „?“ fängt ein neuer Satz an; ein unauffälliger Name ist dort aber eher ein Zuruf.
                anew = starts or before and re.search(r"[!?]", before[3])
                rare = ending in RARE_ENDINGS and not (ending == "bet" and BET_NEXT.match(text, end))
                if (rare and (at_end or anew or introduced)
                        or promoted and (at_end or goes_on and (anew or introduced))
                        or goes_on and (previous == "visit" or (called or anew) and BRAND.search(name))
                        or at_end and goes_on and (called or starts)
                        or OFFER_AFTER.match(text, end) or offered and introduced and GOODS_AFTER.match(text, end)
                        or offered and pitched(text, match.start(), end, opening)):
                    return True
    return False
