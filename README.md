# Memeconomy

Bot de Discord care pune o economie de tokeni pe canalul de meme și ține clasamente săptămânale, lunare și anuale.

## Pornire

**O singură dată, în Discord:**

1. În [Developer Portal](https://discord.com/developers/applications) → aplicația ta → **Bot**: copiază tokenul (Reset Token) și activează **Message Content Intent** și **Server Members Intent**.
2. Invită botul din **OAuth2 → URL Generator**, cu scope-urile `bot` și `applications.commands` și permisiunile View Channels, Send Messages, Read Message History, Embed Links, Add Reactions, Manage Messages.
3. Settings → Advanced → **Developer Mode**, apoi click dreapta pe canalul de meme → **Copy Channel ID**.

**Pe calculatorul care îl rulează (macOS sau Linux, Python 3.10+):**

```bash
git clone https://github.com/fictionmind/memeconomy.git
cd memeconomy
./install.sh      # prima dată creează .env și se oprește
nano .env         # BOT_TOKEN și CHANNEL_ID
./install.sh      # verifică serverul și pornește botul ca serviciu
```

Scriptul rulează întâi `check.py`, care spune ce permisiuni sau roluri lipsesc, și pornește botul doar dacă nu sunt erori.

- **O singură instanță:** oprește versiunea veche înainte, altfel fiecare mesaj e taxat de două ori.
- **Soldurile vechi:** pune `tokens.json` lângă `bot.py` înainte de prima pornire (sau lângă baza de date, dacă ai setat `DB_FILE`). Se importă o singură dată.
- **Actualizare:** `git pull && ./install.sh`
- **macOS:** botul pornește după login. Mac-ul trebuie să rămână pornit, cu contul logat; un MacBook cu capacul închis intră în sleep. Clonează în folderul personal (`~`), nu în Documents sau Desktop, unde macOS poate bloca accesul serviciilor.

Fără serviciu, de exemplu pe Windows: `pip install -r requirements.txt`, `python check.py`, apoi `python bot.py`.

## Comenzi

| Comandă | Ce face |
|---|---|
| `/memari [perioada]` | Cei mai buni memari: săptămâna (implicit), luna, anul sau tokeni |
| `/mema [perioada]` | Mema cu cele mai multe reacții |
| `!tokens [@user]` | Soldul și câte meme mai poți pune acum |
| `!leaderboard` | Clasament după tokeni |
| `!leaderboard week` / `month` / `year` | Cei mai buni memari (merge și `saptamana` / `luna` / `an`) |
| `!tokenhelp` | Regulile |
| `!give @user N`, `!take @user N` | Doar moderatori |

## Cum se calculează clasamentul

- Un punct pentru fiecare om care reacționează la o imagine sau un video, oricâte emoji pune. Reacția proprie și cele ale boților nu contează.
- Reacția contează în perioada în care a fost dată. La egalitate câștigă cine a avut nevoie de mai puține meme.
- Bonusul de booster dă tokeni în plus, nu puncte. Memele șterse nu se numără.
- Reacțiile din ultimele 7 zile primite cât botul era oprit se recuperează la pornire.
- Săptămâna e luni–duminică. Clasamentul final se postează automat la miezul nopții, după încheierea perioadei.

## Calitate și anti-spam

- Un mesaj costă 3 tokeni: doar text, doar o poză/un video sau poză cu text. Comenzile sunt gratuite, iar fiecare fișier în plus din același mesaj costă încă 3.
- Maximum 3 meme „slabe” pe zi (sub 2 reacții). Când una ajunge la 2 reacții, se eliberează un loc.
- Maximum 5 poze/video pe zi în total. Același fișier nu poate fi repostat.
- La miezul nopții, cine are sub 3 tokeni primește 10.
- Duminică la 00:00, cine are sub 10 tokeni ajunge la 10, iar cine are peste 20 rămâne cu 20. Între 10 și 20 nu se schimbă nimic.
- Ștergerea unei meme nu eliberează un loc.
- Reacțiile de la conturi mai noi de 14 zile sau de la membri intrați de mai puțin de 3 zile nu contează.
- Mema săptămânii aduce autorului 10 tokeni, mema lunii 20, mema anului 30. Moderatorii nu au limite și nu plătesc.

Toate valorile sunt constante la începutul lui `bot.py`.

## Baza de date

SQLite, în `memeconomy.db`. Nu se salvează conținutul mesajelor, doar o amprentă (hash) a fișierelor. Backup fără să oprești botul: `sqlite3 memeconomy.db ".backup copie.db"`.
Pe un hosting care șterge discul la redeploy, setează `DB_FILE` pe un volum persistent.

## Teste

`python -m unittest`
