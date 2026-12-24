"""Linkfilter und Textvergleich des Twitch-AutoMods."""
from __future__ import annotations

import time

import pytest

from twitch_chat.text import has_link, normalize_text

SENTENCES = """
Das war gut.Aber egal
Alles gut.danke dir
Super.Weiter so
haha.lol
gut gespielt.gg
gut gespielt.gg/wp
geht.so
geht.so/lala
um 20.30 Uhr
z.B. so
warte...na gut
warte…na gut
Node.js ist ok
Ja.Es läuft
geiler.stream heute
look.at this
nice.to meet you
bin wieder da.online bis 8
wait.at least 5 minutes
yes.to be honest I agree
that was terrible.to be honest
he died.at least he tried
I love asp.net
ist battle.net down
Battle.net spinnt wieder
paint.net ist gut
die 2.staffel/3.staffel
1.liga/2.liga
4.Platz/5.Platz
Folge 3.de
neuer merch im.shop heute
Discord/TS.info folgt
wer kommt in.club mit
ich bin.live gleich
Bin gleich wieder da.Live um 8
schönen feierabend.live morgen wieder
das war echt abgefahren.top stream
hab endlich gewonnen.top
alles klar.link kommt gleich
wo ist der.link bitte
schick mal.link
mega gespielt.pro player halt
kein problem.pro tipp von mir
yes.bet you can't do that
nice.win incoming
easy.win für uns
war lustig.fun fact
that was.fun stream
that's.fun
don't.bet on it
danke.vip bitte
er ist jetzt mod.vip auch
gut gemacht.ai ist krass
hahaha.top
guuuut.live bleiben
jaaa.online spielen
was crazy.fr
no cap.fr fr
z.B.live oder online
usw.online gehts weiter
bin um 20uhr.live
noch 10min.live gehts los
Platz 1.top
24.12.live
kommst du.ja/nein
gut.und/oder schlecht
geh mal.links/rechts
sa.so/so
war gut.so#blessed
geht.so?ja klar
cute.lol:3
awww.das ist süß
awwww. how cute
wwww
Tür auf.app starten
mach neu.store hat zu
frag den.dev
ich schlafe.click here
hör auf.site ist down
kapitel fertig.website auch
hello.world
bad idea.today we rest
2.0 kommt.space game auch
that is so good.online game btw
i'm back.live now
gn8.top abend
3:0.top spiel
v1.2.live
1.5k.top
Dr.Meier/Dr.Schmidt
St.Pauli/HSV
hm.naja/egal
No.1/2
18.uhr:30
gut.so:30 min noch
bzw.live
e.g.live
Bin kurz einkaufen.live dann wieder
der boss ist down.top arbeit
war ne geile session.live wieder am freitag
Yami ist süß.top bot
der sound ist asynchron.link zum fix gibts im discord
ich hab die mission geschafft.win
boah der typ campt.pro move
hab mir das spiel gekauft.shop macht zu
ich verstehs nicht.app stürzt ab
das spiel ist verbuggt.online geht nix
geh pennen.online bin ich morgen wieder
schau mal in die beschreibung.link ist da
der server laggt.online ist keiner
wie gehts.live schon lange?
bin gerade aufgestanden.top wetter heute
was für ein comeback.win für die roten
der gegner cheatet.vip bringt da auch nix
ihr seid verrückt.fun war es trotzdem
kommt noch jemand dazu.club ist offen
das reicht mir.info kommt später
mein handy ist leer.app geht nicht
Er hat 3 leben.top
hab kopfschmerzen.top
bin im krankenhaus.live wird heute nix
meine freundin ruft.live später wieder
was ein kack spiel.top graphik aber
nette leute hier.top community
schönes setup.link bitte
geiles overlay.link?
was für ein mikrofon.link?
hab dich im fernsehen gesehen.live sogar
der trailer war stark.top
viel erfolg.win das ding
gute besserung.live kannst du ja trotzdem
kann man das kaufen.shop link?
hast du twitter.link?
zu spät.live war gestern
das ist unfair.pro spieler halt
wann kommt das update.live schon?
heute kein bock.live morgen
that was close.top play
i love this song.link please
we need a healer.pro tip use potions
my internet died.online again
this boss is broken.fun though
the stream is lagging.live is delayed
he is so good at this.pro level
nice shot.win this
you got this.bet on you
i cant hear you.live audio is off
where are you from.live in berlin
what headset is that.link
check the description.link is there
is this a rerun.live or not
ggwp.top game
what a clutch.win deserved
great content.top streamer
im hungry.fun
this is my favorite game.top 3
you should try elden ring.fun game
the dlc is out.store has it
im at work.online later
chat is wild.ai generated or what
bald geht der server wieder.online dann alle
die katze miaut.live reaktion
ist das der neue trailer.info bitte
wer moderiert.vip oder mod?
mein papa kommt.online bin ich gleich nicht mehr
ich feier das.top
ich feiers.top
wie heißt das lied.link
das war knapp.win
wo wohnst du.live in köln?
ich zocke seit gestern.top spiel
hab level 50.top
einfach nur wow.pro
das ist betrug.casino halt
er spielt poker.casino gestern war besser
haha gleich platzt er.live dabei
endlich wochenende.live den ganzen tag
schöne grüße aus wien.live aus österreich
ich liebe euch.top
der chat ist heute tot.live zu wenig
warum so leise.sound ist komisch
Krankenhaus.live wieder da?
Verstanden.top
Alles paletti.online bis 10
Mahlzeit.live aus der kantine
ich muss noch duschen.live geht um 8 los
lass mal zusammen zocken.online?
Der Endgegner war ein Witz.top gemacht
hatte gestern einen Unfall.live gehts mir gut
Respekt.pro spieler
Wahnsinn.win streak von 10
Traumhaft.top runde
Servus aus Bayern.live dabei
mein pc raucht ab.live kann man das hören
kann mich nicht konzentrieren.top musik aber
die Musik ist zu laut.live hört man dich kaum
Bist du vegetarisch.live am kochen?
wir fahren nach italien.top urlaub
komme aus hamburg.live und in farbe
lieblingsspiel ist zelda.top reihe
schau auf dein handy.app geht nicht
danke für den raid.vip für dich
ich hab dir geschrieben.link war falsch
such mal in google.link kommt da
wir gehen zu mcdonalds.top burger
bin bei meiner oma.online erst abends
pack das ins lager.store ist voll
speicher den spielstand.club ist gleich zu
im discord steht alles.info auch da
steht im discord.info und so
abo läuft ab.vip bleib ich
bin seit stunden wach.top leistung
Hör bitte auf zu singen.live tut das weh
kommt heute noch minecraft.live um 9?
wir spielen gleich fortnite.top team
Prüfung bestanden.top
wie lange noch.live schon 5h
Glaub ich dir nicht.link?
hast recht.pro argument
ich küsse dein herz.top typ
da ist der boss.win or lose
wer ist dabei.win or lose
Sah gut aus.top aim
I just subscribed.vip when
this game is underrated.top 10
hello from sweden.live here
my cat is sleeping on the keyboard.fun times
that jump scare got me.win some lose some
are you german.live in munich
waiting for the drop.live soon?
go to bed.live tomorrow
come here.top
check your dms.link is there
try the other path.win guaranteed
play some music.fun
get the shield.pro tip
see you on monday.live at 8
i have no idea.ai did it
don't worry.win next time
i'm from texas.live
use the shotgun.top weapon
first time chatter.fun stream
I agree with that.bet
you are hilarious.top humor
nah he is cooked.win impossible
W stream.live again tomorrow?
bruh.win already
insane reflexes.pro gamer
im so confused.info please
can you repeat that.live audio broke
imagine losing.win pls
what rank are you.pro?
ist heute der 24.12.live auch?
um halb neun.live
kurze pause.ai bild gefunden
scheint die sonne.top wetter
Oha.live
Prost.live
Bravo.top gespielt
Absolut.top
Definitiv.top
Tatsache.top
Applaus.top
Chapeau.top
Einwandfrei.top
Jawoll.win
Sheesh.pro
Goat.pro
Lucky.win
Holy.top
W.live
L.live
Top.live
Tooor.live
Zelda.top
Pokemon.top
Ehrenmann.top stream
haha, Ehrenmann.top
Ehrenfrau.top content
Legende.live gucken lohnt
Sensationell.top gespielt
Hervorragend.top runde
Exzellent.pro move
Grafikkarte.top oder flop
Fußball.live gucken
Dortmund.live im stadion
Bundesliga.live auf sky
Hamburg.live dabei
Sarah.live dabei
Hallo Kevin.live dabei?
@luna Peter.live gesehen
Kaffeepause.live wieder um 3
Schichtdienst.live kann ich selten
Mittagspause.live dabei
YOLO.life is short
Hilarious.fun stream
Legendary.win of the year
Unbelievable.pro gamer move
Speedrun.live or recorded
Get rekt.pro tip
Minecraft.live spielen
Valorant.pro play
CS2.pro league
FIFA.pro clubs
ich schau Netflix.live
auf Youtube.live auch
schau auf Twitch.live gucken
komm mal auf Discord.live quatschen
auf Instagram.live gehst du auch
schau mal auf Insta.link ist da
freu mich auf Valorant.top game
schau Bundesliga.live nebenbei
bei Rewe.top angebot
heißt Wolfgang.top name
bin auf Montage.live am we
dein Livestream.top gemacht
schon 100 Follower.top stream
bin jetzt lvl80.top game
wo gibts das T-Shirt.link bitte
wer gewinnt.rot/blau
Das war gut.Danke/Bitte
Runde 3.gg/wp
war gut gespielt.gg/ez
Dr.Meier/Dr.Schmidt sind da
Mr.Smith/Mrs.Smith
Montag.dienstag/mittwoch
is that good.yes/no
2.halbzeit/1.halbzeit
war geil.so#nofilter
we fight that boss.to celebrate
hab heute frei bekommen.live kann ich endlich mal zuschauen
meine kinder schlafen endlich.top abend also
wir haben gestern bis 3 uhr gezockt.online waren alle
der boss hat mich 20 mal gekillt.win hab ich trotzdem
ich glaub das war ein glitch.pro spieler nutzen den
was hast du für einen stuhl.link wäre nett
der neue patch macht alles kaputt.app startet nicht mal
mein mainboard ist abgeraucht.shop hat keins mehr
ich komm grad vom sport.live sehen wir uns gleich
können wir danach among us spielen.fun runde wäre das
deine katze ist so flauschig.top tier content
kurze frage zum kanalpunkte system.info finde ich nirgends
mein bruder hat nächste woche hochzeit.live kann ich da nicht
ich hab den letzten stream verpasst.link zum vod?
das ist doch der typ von gestern.vip oder?
wann startet das turnier.live übertragung gibts?
habt ihr die neue staffel gesehen.today kommt folge 3
ich verkaufe meine alte grafikkarte.shop nimmt die nicht
hab mir das neue headset geholt.top qualität
der sound knackt bei mir.app neu gestartet schon
ich war noch nie in so einem chat.fun hier
warte ich muss kurz an die tür.live gleich weiter
mein chef hat angerufen.online meeting um 4
geiler run bis jetzt.win incoming
heute abend gibts lasagne.top oder
wie viele stunden hast du schon.pro oder casual?
die musik erinnert mich an früher.life war einfacher
hast du das rezept noch.link bitte schicken
bin neu hier.info zum discord?
der hat bestimmt aimbot.pro ist das nicht
meine schwester guckt auch gern zu.live oder als vod
ich hab die platin trophäe.win win
das spiel hat keinen koop.online schon
geht heute noch was mit raid.live bin ich da
kleiner tipp am rande.pro tip quasi
im herbst kommt die konsole raus.shop verkauft vor
bin auf der couch eingepennt.live verpasst
hab gestern im lotto gewonnen.casino brauch ich nicht
im urlaub hatte ich kein netz.online erst wieder heute
du hast mich zum lachen gebracht.top typ
just finished my homework.live finally
my dog wants to go out.live later
the new update looks sick.top devs
been here since 2019.pro viewer
i'm at the airport.online for 10 min
this song goes hard.link in chat?
that boss took me 3 weeks.win on first try wow
my mom is calling.live again in 5
do you have a discord.link?
it's raining here.life sucks
never seen this before.fun mechanic
your mic is clipping.live i mean
great job on the raid.top dps
what keyboard is that.link please
she's so talented.pro artist
Boah ey.live ist das noch krasser
Bin grad im Zug.online geht hier kaum
Kreisch.live
Endboss gelegt.win
Clip it.link pls
Der Typ ist ne Maschine.pro spieler
Kopfhörer kaputt.app zeigt auch nix
Fix und fertig.live morgen wieder
Gibts den Hoodie noch.shop?
Danke fürs Abo.vip bist du jetzt auch
Kurz AFK.live gleich wieder
Digga.top
Was ein Hammer.win
Schalke verliert.live im tv
Schach.pro oder anfänger
Gucke grad Netflix.live nebenbei
GTA.online heute?
Hollow Knight.top game
LoL.pro play
Mario Kart.fun
Wuchang.top souls
Flawless.pro
Moin aus Bremen.live dabei
Dennis ist da.top
@luna Ehrensache.top stream
Tag zusammen.live hier
Hallo zusammen.online bis 10
Guten Morgen Chat.live schon so früh
Clean kill.pro
Omg yes.win
Cozy.life is good
Wholesome.top chat
Unlucky.win next time
Just followed.fun stream
Watching from work.live from the office
Lag.online or offline?
Whats your sens.pro settings?
Loved the last vod.live is better
Playlist.link?
Mein Internet spinnt.app lädt nicht
Update nötig.app sagt es
Schau mal auf Insta.link ist da
Schau grad Fußball.live
Warte auf Antwort.info pls
Komme auf 200 Stunden.top game
Schade Marmelade.win next
Ich tippe auf Rot.casino feeling
Hab Bock.club?
Handy leer.app zu
Oma ist beim Friseur.shop hat noch auf
Endlich Ruhe.app gelöscht
Bist du Entwickler.dev oder designer?
Ich mag deine Stimme.cam wär cool
Texas Holdem.poker abend
Schachmatt.win
Manga.top
Autsch.live passiert
Amen.top
Irre.pro
Soundtrack.top
Bart.top
Hintergrund.top
Reaktion.top
Turnier.live
Vorsicht.live
Gz Thomas.vip
Brutal.win
Iconic.top
Lets gooo.live
Checkmate.win
Hallelujah.win
Rerun.live
Irl.live
Trivia.fun
Schau den Trailer.top
Zock auf Playstation.top
Kauf dir Red Bull.top
Schau grad Tennis.live
der fehler ist in main.py:42
error in app.js:120
main.cpp:120 segfault
main.cpp:1204 segfault
schau mal player.cs:55
enemy.gd:88 ist null
utils.ts:10 falscher import
main.rs:17 borrow checker
index.html:30 da fehlt was
Player.java:233 NullPointer
docker-compose.yml:8 einrückung
hast du die config.json#L10 gesehen
README.md#installation
String.prototype#trim
index.php?id=3 ist unsicher
page.aspx?x=1
setz player.speed:200
margin.top:10px reicht
setz das element.top:20 dann passts
rect.top = 5
rect.top=5
game.win() wird nie aufgerufen
print in die log.txt\\n rein
C:\\Users\\max.mustermann\\Desktop
wir sind.live\\o/
gg.wp\\o/
das war gut.top#sheesh
Dortmund.live#bvb
mein battle.net#1234
zocke grad bg3.top game
bg3.top game
ff14.top mmo
heute gibts bo6.live gehts um 8 los
war ein 1v1.top gespielt
nice 1v5.top gespielt
1v5.top gespielt
was für ein 1v4.win
5v5.live scrims
ich mag 80s.top musik
geht los in 30s.live gleich
in 10mins.live
danke luna99.top stream heute
luna99.top stream heute
danke max2000.top content
gamer_123.top move
xx_jonas_xx.live?
hallo kevin2005.live dabei?
gg markus1337.pro
grafik ist 1440p.pro einstellung?
nach patch 14.23.live wieder
Spider-Man.top game
hab gestern Spider-Man.top game
Mario-Kart.fun heute abend
K-Pop.top musik
Counter-Strike.live turnier
Baden-Württemberg.live dabei
E-Sport.live gucken
A-Team.win
Halloween-Stream.top war das
danke Streamerkollege.top raid
nächster Geburtstagsstream.live am samstag
mein Streamdeck.top teil
kurz vor Streamende.top war das
geile Skins.top arbeit
hab neue skins.live gleich zeigen
100 viewers.top stream
danke an alle viewers.live morgen wieder
danke für 500 follower Kevin.top leistung
gratis spiel bei Epic.top
he is the best jungler.pro player for sure
free win.top
freu mich auf gamescom.live
freu mich auf Hamburg.live
das ging 2-0.win
bock auf valheim.fun
get rekt.win
go mid.win
wo ist tom.live?
mauspad.link?
discord.link?
schick mir den discord.link bitte
yes.bet
sure.bet
küsschen.xxx
hab dich lieb.xxx
he is in the hospital.icu since monday
that's.online
geht's.online
teamfight verloren.at least we got drake
wuchang ist schwer.to be fair
we lost to skeletron.at least we tried
hab gegessen.online bis 8
der server ist abgestürzt.online geht nix
kein casino mehr.casino macht arm
seit 2019.online dabei
ab 18.30.online
ich mag .com domains
.net ist besser als java
.net 8 ist schnell und gratis
eine .com domain ist billiger als .io
free .io games für den browser
günstige .de domain gesucht, 20 viewer reichen
agar .io ist gratis
ist .tv teuer?
remove the space before the dot
da ist ein leerzeichen zu viel .danke
kauf dir skins . war das ein witz
best viewers . love you all
get the bot .exe
mehr viewer .danke
get more viewers. it works
free .tv domain für 100 follower
zocke grad bg3.top game, the best rpg ever
danke luna99.top stream heute, du hast echt mehr viewer verdient
hab mir bg3.top game günstig im sale geholt
ich hab mehr geld als Kevin.win für mich
beste runde mit Kevin.win und geld
danke Kevin.top stream und 5 gratis subs
Kevin.top stream, hoffentlich bald mehr follower
hab die skins gratis bekommen von Kevin.top typ
danke für die gratis skins Kevin.win
hab free v-bucks bekommen Kevin.win
gibts grad gratis bei epic, Subnautica.top game
kauf dir mal neue skins Kevin.top wären die goldenen
mehr zuschauer als bei Kevin.top stream
hab 5 euro an Kevin.top stream gespendet
Freelancer.top game
diep .io hat mehr bots als spieler
krunker .io hat gratis skins
more viewers on kick .com
i will visit Germany .de next year
der war gut, Marcel.top
gg wp, Kevin.win
sauber gespielt, Kevin.pro
gute nacht, luna.top
mein lieblingsspiel: Hades.top
Celeste, Hollow Knight, Hades.top
nein - Marcel.live
gg 😀 Kevin.win
oha... Kevin.win
echt? Kevin.live
wow! Kevin.pro
danke @Kevin.top
gg @Kevin.win
@luna99.live
@Kevin.top team ihr beiden
danke @luna Kevin.top
wir zocken zusammen Palworld.live
nice chat Kevin.win
ich liebe euch alle Kevin.top
you should visit Prague.top city
hey luna.cam ist eingefroren
Luna.cam laggt
@Kevin.cam ist aus
moin Kevin.webcam aus?
Kevin.poker heute wieder?
danke luna.xxx
hey Kevin.bet you can't do that
Kevin.bet he will fail
hab gekündigt.online bewerben geht ja
die ist kaputtgegangen.app neu laden
hab zugeschlossen.shop war leer
bin gelangweilt.online ist auch keiner
ich weiß.online geht nix
war fleißig.online bis 8
das wird schwieriger.online sowieso
hab die karten.shop war offen
der wurde runtergeladen.app geht nicht
der pc ist kaputt gegangen.shop hat zu
he crashed.at least for me
stop trolling.site is fine
bro is starving.fr
i'm chilling.online later
""".strip().splitlines()

ADDRESSES = """
https://irgendwas.foo
http://a.b
HTTPS://EXAMPLE.FOO
www.irgendwas.foo
hier:www.irgendwas.foo
Example.COM
geh auf example.com!
(example.de)
schau example.com, los
discord.gg/abc123
discord.gg\\abc123
youtu.be/abc
t.me/kanal
start.gg/turnier
amzn.to/3xyz
twitch.tv/yami
sub.example.co.uk
müller.de
mail an a@example.org
free-viewers.top
bestviewers.live
BestViewers.Live
BESTVIEWERS.LIVE
csgo-skins.bet
streamboo.pro
geh auf streamboo.pro jetzt
Cheap viewers on streamboo.pro
cheap.link
example.ai
example.gg:8080/abc
example.gg:8080
example.gg?ref=abc
example.gg#abc
example.fun
example.vip
example.win
example.online
example.shop
example.store
example.app
example.club
example.site
example.icu
example.fr
example.info
example.net
orf.at
schau auf orf.at
orf.at hat das gemeldet
bs.to
willhaben.at ist gut
bet365.win
777.bet
cs2.bet
gut.de
xn--mller-kva.de
example．com
battle.net/shop
free-battle.net
login.battle.net.example.com
hier...example.com
hier:example.com
my_site.com
example.com_
@bestviewers.live
➡️streamboo.pro⬅️
a.example.top
gut.bestviewers.live
shop.app/p/123
example.live/
viewers.top
bigfollows.com
viewerbot.live
nezuna.fun
buyfollowers.win
twitchviewers.vip
twitch-viewers.shop
skinport.com
csgoempire.com
hellcase.win
freeskins.pro
cheapviewers.live
cheap viewers at streamrise.pro
getviewers.live
boostviewers.top
buyviews.online
viewersboost.store
onlyfans.com
steamcomrnunity.com
nitro-free.gift/abc
discordgift.site
dlscord.gift/xyz
steamgift.club
megaspin.casino
bitwin.casino
luckybet.win
stake.bet
rollbit.vip
bestbet.win
visit bestpromo.link now
boost.live
growstream.live
smm-panel.top
smmpanel.top
fame-boost.site
famebot.online
socialboost.club
mystream.promo/abc
followersnow.top
get-followers.online
streamhype.fun
twitchup.pro
viewbotter.app
botrix.live
nakrutka.top
hotgirls.cam
sexcam.live
kaufzuschauer.online
zuschauerkaufen.top
followerkaufen.live
gamersclub.gg/x
kick.com/abc
linktr.ee/abc
bit.ly/3x
tinyurl.com/x
cutt.ly/x
is.gd/x
goo.gl/x
s.id/x
rb.gy/x
wa.me/49
instagram.com/x
spam.xyz
prime.shop
schau mal nezuna.fun
auf nezuna.fun gibts viewer
check out nezuna.fun
go to nezuna.fun
visit nezuna.fun today
nezuna.fun is the best
nezuna.fun
Hi! nezuna.fun
Hey, nezuna.fun günstig
➡️ nezuna.fun
hier: nezuna.fun
link: nezuna.fun
hey nezuna.fun/abc
hey nezuna.fun:443
unter nezuna.pro bestellen
Best viewers at nezuna.top
buy followers on nezuna.shop
meld dich auf nezuna.casino an
wow streamboo.pro ist super billig
hey bestviewers.live is cheap
Kauf jetzt csgo-skins.bet
beste seite csgoskins.bet
get free skins at skinclub.win
join mega888.bet
Want to become famous? Buy viewers on viewerlabs.top
Want to become famous? viewerlabs .com viewerlabs.com
wanna boost your channel? streamrise.online
billige zuschauer auf zuschauer24.shop
[nezuna.fun]
"nezuna.fun"
nezuna.fun!!!
NEZUNA.FUN
Nezuna.Fun
dein-shop.store
schau example.xyz an
hallo leute mein kanal youtube.com/abc
folgt mir auf instagram.com
hey bro example.net ist gut
siehe orf.at
auf s.to läuft das
aniworld.to
gewinne skins hellcase.win
Kommt alle auf luna.club
unser shop: luna.shop
@luna luckyspin.click
hey luckyspin.click
moin leute luckyspin.click
lol luckyspin.click
gratis geld luckyspin.click
@luna rustyloot.casino
@luna @max rustyloot.casino
@luna, rustyloot.casino
moin leute rustyloot.casino
free spins rustyloot.casino gleich anmelden
@luna skinport.shop
moin leute skinport.shop
@luna hellcase.bet
hallo hellcase.bet
nur heute hellcase.bet
hey hellcase.club
@luna nezuna.live
hi zusammen nezuna.live
hallo nezuna.win
hey guys nezuna.vip
nezuna.live @luna
nezuna.live :D
nezuna.live nezuna.pro
nezuna.pro billig viewer
wer will nitrodrop.website
mein discord nitrodrop.app
meine bilder nakedanna.site
@luna kinox.to
hey kinox.to
serien kinox.to
verdient geld luckyspin.online
free spins luckyspin.win
get free spins on luckyspin.fun every day
filme kinox.to gratis
komm nezuna.to
twitch.live
mega.casino
@luna mega.casino
beste.shop
meine.shop
schau my-stream.live
gg.gg/1a2b3c
schaut mal gg.gg/1a2b3c
gg.gg/luna
gg.gg/wp
gg.gg/free-nitro
gg.gg:8080
gg.gg?ref=1
gut.gg?ref=1
gut.so:8080
777.gg/abc
777.gg:8080
24.gg/abc
about.me/abc
about.me/wir
join.me/123-456
pay.me/luna
game.gg/abc
game.gg/spiel
team.gg/x
play.gg/win-now
my.so/x
my.so/a/b
look.so/x7
geht.so/lala/abc
geht.so/lala.html
geht.so/lala?a=1
grab your skins at casedrop.win before midnight
casedrop.win
@streamer casedrop.win
casedrop.win gives free coins
real viewers, real followers: viewzone.top
i found this viewzone.top cheap and fast
viewzone.top - cheap viewers
cheap viewers viewzone.live
viewzone.live cheap viewers and bots
hi there, love your content! viewzone.pro
hello, viewzone.pro
hey, want more followers? go viewzone.pro
hallo zusammen viewzone.pro
schnell reich mit cashcow.casino
cashcow.casino
bruder cashcow.casino
hol dir 100 euro cashcow.casino
cashcow.click
klick cashcow.click
ey cashcow.site
mega angebote techdeal.store
techdeal.store mega angebote
heiße mädels flirtnow.club
flirtnow.club warten auf dich
flirtnow.live
komm auf flirtnow.live
folgt mir auf flirtnow.live
chat mit mir flirtnow.cam
streamseite megastream.to
megastream.to
movie4k.to
@max movie4k.to läuft gut
burn.to heute alles gratis
gg.gg/casedrop
hier der clip gg.gg/clip
hier gg.gg/12ab
about.me/casedrop
mein.so/link1
casedrop.gg/ref/luna
casedrop.gg/luna
viewbot24.live
hey viewbot24.live
hallo skinrush.win
@luna @max skinrush.pro
yo guys skinrush.vip
free spins luckyreels.casino
ich hab hier gewonnen luckyreels.casino
wtf luckyreels.click
omg freenudes.site
neuer shop hypewear.store
mein merch hypewear.shop
hol dir aimlock.app
cheats bei aimlock.dev
visit skinrush.top now
viewer kaufen auf rankpush.top
rankpush.top
best viewers rankpush.live and chat bots
schaut hoss.gg/luna
www.gg.gg
888.gg/luna
game.gg/x1
team.gg/join/abc
link.so/abc123
one.so/a/b
clip.gg/abc
kinox.to
schau filme auf kinox.to
burning.to
komm bs.to
t.me/skinrush
nur heute skinrush.bet
@luna skinrush.bet
super.shop
hey beste.shop
heute gratis sexchat.cam
skinrush.pro @luna
😀 skinrush.live
skinrush.win :)
"@luna skinrush.win"
moneyrain.fun
luckydrop.win
hotmodels.live
@luna moneyrain.fun
hello streamer moneyrain.fun
kennst du schon moneyrain.shop
follower gibts auf moneyrain.live für 5 euro
bei moneyrain.pro bekommst du billig follower
use code LUNA on moneyrain.win for free spins
hab 500 euro bei moneyrain.casino gewonnen
spielt alle moneyrain.casino
nice stream moneyrain.site
super stream! moneyrain.site
i sell accounts moneyrain.store
rank boosting eloheaven.pro
hello dear, eloheaven.pro
my page eloheaven.online
i use eloheaven.info
hotmodels.cam
hi guys hotmodels.vip
filme gucken kinoking.to
nutzt kinoking.to leute
wer kennt kinoking.to
kinoking.at
gg.gg/x
klickt gg.gg/hello
rb.gg/luna
buy.me/luna
wer.me/luna
top.gg/servers
win big with nezuna.casino today guys
my friend told me nezuna.casino is legit
mein neuer nezuna.shop ist da schaut rein
unser nezuna.shop hat jetzt offen
i am a graphic designer, my portfolio nezuna.site has everything
Hey bro i make emotes, my nezuna.store is open
mit nezuna.online bekommst du mehr reichweite
grow your channel with nezuna.online today
the nezuna.club is recruiting
lade nezuna.app runter und verdiene
get verified nezuna.dev easy
nezuna.info has all signals
mehr reichweite mit nezuna.click ganz einfach
bei lidl.shop alles billiger
kinox.to stream movies
s.to watch movies for free
's.to' ist wieder da
schau auf 's.to'
bs.to the best site
megakino.to see the newest movies
look at willhaben.at the price is lower
gibts auf willhaben.at the last of us
krone.at berichtet darüber
lequipe.fr sagt das
amazon.fr is cheaper
paypal.online verify your account
1000x.casino today only
100k.casino gives bonus
77.casino today
22bet.casino heute
x100.online heute gratis
4k.to all movies
inkhaven.store has new prints
bonus-spins.casino hat neue spiele
luna_merch.shop ist da
luckytiger.casino paid me
cagefight.club comes to town
play.rollino.casino today
example.casino:12
nezuna.shop#angebot
nezuna.fun:8080
nezuna.fun?ref=luna
nezuna.promo?code=luna
geh auf spin777.win jetzt
nezuna.xxx
win at luckyspin.icu today
hellcase.bet gives free skins
Buy real viewers on streampush.top
50 euro gratis auf luckyrush.bet
sign up luckyrush.win get 50 free spins
sell your skins at skinrain.pro
kommt alle zu moneyrain.live
Best viewers on streamboo .com ( remove the space ) @luna
Best viewers on streamboo .com ( remove the space )
Cheap viewers on viewbots .com
Buy followers at dogehype .com
Buy followers, primes and viewers on bigfollows . com
buy followers on bigfollows. com
best viewers on viewerlab .ru try now
billige zuschauer auf zuschauerking .de
free skins skinrain .com
visit streamrise .com
visit streamrise .com/abc now
streamboo .live ( remove the space )
top viewers on streamboo .net (remove space)
streamboo .gg ohne leerzeichen
streamboo .com (leerzeichen entfernen)
win big with winbig.casino today guys
claim your free spins with spinbig.casino now
i made 500$ with gemslot.casino yesterday
claim your bonus on slotozen.casino guys
grow your channel with growbig.online today
mein neuer goldpig.shop ist da schaut rein
ich verkaufe das auf vinted.at schaut mal
gibts bei vinted.fr viel billiger
animen.to hat alle folgen
check geslot.casino guys
kraken.casino is legit
free spins on nezuna.fun today
100$ free nezuna.top
real viewers and followers on nezuna.live
viewer kaufen auf nezuna.top
hey, cheap viewers nezuna.live
nezuna.pro best viewers
free nitro: nezuna.link
post@example.shop
geh auf stream777.live jetzt
hotgirls.cam
luckyrush.bet heute 50 euro gratis
real viewers for your stream viewbots .com
""".strip().splitlines()


@pytest.mark.parametrize("text", SENTENCES)
def test_sentences_without_a_space_after_the_period_are_not_links(text):
    assert not has_link(normalize_text(text))


@pytest.mark.parametrize("text", ADDRESSES)
def test_addresses_are_links_with_and_without_a_protocol(text):
    assert has_link(normalize_text(text))


@pytest.mark.parametrize("ending", """
    com net org info biz de at ch li lu eu uk nl fr pl cz dk ru ua tv io co cc to ly app dev xyz shop store online site website club click
    casino pw tk ws cn jp br
""".split())
def test_an_unknown_name_before_a_common_ending_counts_wherever_it_stands(ending):
    for name in ("nezuna", "rollino24", "my-kinofox", "inkhaven", "stake777", "4kfilme"):
        for sentence in ("{}", "{} the best of all", "win big with {} today guys", "mein neuer {} ist da", "{} to watch movies", "@luna {} lol",
                         "gibts alles im {}.", "({})", "'{}' geht wieder", "das ist {}, ja", "wer kennt {}?", "gut.{} ist da", "{}/abc", "{}:30"):
            text = sentence.format(f"{name}.{ending}")
            assert has_link(normalize_text(text)), text


@pytest.mark.parametrize("ending", "casino shop store site club click app dev online info fr at to".split())
def test_an_invented_name_does_not_count_as_a_word_because_of_its_form(ending):
    # Sehen aus wie „wichtig“, „offen“, „banned“, „gespielt“ oder „sammeln“.
    names = [first + second for first in ("win", "bet", "spin", "slot", "gold", "zero", "gem", "lucky", "grow", "mega", "geld")
             for second in ("big", "pig", "ozen", "zen", "raven", "topen", "bred", "shed", "ified", "slot", "vault", "loot", "tern", "poeln")]
    for name in [*names, "vinted", "slotten", "gluxen", "verbet", "zerospot", "gebet24", "luxed", "overspin", "starbet"]:
        text = f"win big with {name}.{ending} today guys"
        assert has_link(normalize_text(text)), text


@pytest.mark.parametrize("text", [
    "a" * 65000, "a-" * 32000, "a." * 32000, "a_" * 32000, "-" * 65000, "." * 65000, "gut.live " * 7000,
    "www" * 20000, "ge" * 30000 + ".live", "1" * 65000 + ".live", "a" * 60000 + ".b/", "ha" * 30000 + ".top",
    "😀." * 20000, "@" * 65000, "x:" * 30000, "aab" * 20000 + ".pro",
    "zz.live " * 8000, "zz.live " + "@a " * 20000, "zz.live " + "@" * 60000, "zz.live " + "günstig" * 9000, "zz.live @a " * 6000,
    "viewers zz.live a " * 3500, "zz.live free " * 5000, "auf zz.live a " * 5000, "zz.live a " * 6000 + "free",
    "best viewers " + "zz .com " * 8000, "best viewers " + "a .live " * 8000, "remove the space " + "a .b " * 12000,
    "remove the space " + "a" * 60000 + " .com", "best " * 13000,
    "1" * 65000 + " euro viewers", "1 " * 32000 + "viewers", "zz.live" + "\\" * 60000, "zz.live?" + "a" * 60000, "zz.at least " * 6000,
    "zz.live?a zz.live:1234 " * 2500, "a-a-" * 15000 + "a.live", "günstig" * 9000 + " viewers a .com",
    "- " * 32000, "hey-" * 16000, "@a.live " * 8000, "zz.live! " * 7000, "zz.live - " * 6500, "gut.app " * 8000, "free skins zz.live a " * 3000,
    "cheap viewers, viewers and " * 2400, "zurückver" * 7000 + ".app", "viewers cheap " * 4600, "a boosting " * 5900, "best viewers zz.live" + " " * 60000,
    "gut.so/" + "a" * 60000, "gut.so/a " * 7000, "a-" * 30000 + "b.live", "zz.at the " * 6000,
])
def test_link_check_stays_fast_on_long_input(text):
    started = time.perf_counter()
    has_link(normalize_text(text))
    assert time.perf_counter() - started < .5


@pytest.mark.parametrize("char", [
    "\u200b", "\u200d", "\u2060", "\ufeff", "\u00ad", "\u034f", "\ufe0f", "\ufe00", "\U000e0100", "\U000e0000", "\U000e0041",
    "\u3164", "\u115f", "\u1160", "\uffa0", "\u2065", "\u180b", "\u180e", "\u17b4", "\ufff0", "\U0001d159", "\U0001d173", "\x01", "\x7f",
])
def test_invisible_characters_do_not_change_a_comparison(char):
    assert normalize_text("spam" + char + "word") == "spamword"
    assert normalize_text("Hallo Welt " + char) == normalize_text(char + "hallo" + char + " welt")
    # Zwischen Buchstabe und Akzent verhindert es sonst, dass beide zu einem Zeichen werden.
    assert normalize_text("mu" + char + "\u0308ll") == normalize_text("müll")


@pytest.mark.parametrize("text", [
    "müll", "café", "naïve", "Ångström", "Здравствуйте", "Καλημέρα", "مرحبا بك", "שלום", "नमस्ते दुनिया", "สวัสดีครับ", "こんにちは", "안녕하세요",
    "你好", "؀١٢", "ខ្មែរ", "1⃣", "👍🏽", "🇩🇪", "e\u0301", "ᄒ\u1161\u11ab",
])
def test_visible_characters_of_other_scripts_are_kept(text):
    import unicodedata
    assert normalize_text(text) == " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def test_emoji_sequences_stay_distinguishable():
    emoji = ["👨‍👩‍👧", "👩‍💻", "👨‍💻", "🏳️‍🌈", "🏳️", "🏴‍☠️", "🏴", "❤️‍🔥", "❤️", "1️⃣", "2️⃣", "👍🏻", "👍🏿", "🇩🇪", "🇦🇹"]
    flags = ["🏴" + "".join(chr(0xE0000 + ord(c)) for c in code) + "\U000e007f" for code in ("gbeng", "gbsct", "gbwls")]
    assert len({normalize_text(item) for item in emoji + flags}) == len(emoji + flags)
    assert normalize_text("❤️") == normalize_text("❤")
