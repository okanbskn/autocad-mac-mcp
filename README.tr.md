# AutoCAD for Mac MCP Sunucusu — Claude / yapay zekâyı AutoCAD'e bağlayın

*English: [README.md](README.md)*

> Autodesk ile bağlantısı yoktur. AutoCAD, Autodesk, Inc.'in ticari markasıdır.

Claude'un (veya herhangi bir MCP istemcisinin) AutoCAD for Mac'te çizim yapmasını, nesneleri sorgulamasını ve düzenlemesini sağlar.

## Nasıl çalışır

AutoCAD for Mac'te ActiveX, .NET ya da soket desteği yoktur; sadece AutoLISP vardır. Bu yüzden iki parça birlikte çalışır:

```
Claude ──stdio──▶ autocad_mcp_server.py ──dosya──▶ ~/acad-mcp/ ◀──dosya── acad-mcp.lsp (AutoCAD içinde)
```

- **acad-mcp.lsp**: Asıl eklenti. AutoCAD içinde çalışır. `MCPRUN` komutu `~/acad-mcp/` klasöründe bekleyen LISP isteklerini çalıştırır, sonucu JSON olarak geri yazar ve hemen biter.
- **autocad_mcp_server.py**: MCP protokolünü konuşan ince bir katman. Her istekte AutoCAD'i öne getirir ve komut satırına `MCPRUN` yazdırır. AutoCAD for Mac'in AppleScript desteği olmadığı için bunu tuş gönderimiyle yapar. Ek paket gerektirmez, Python 3.8+ yeterlidir.

## Kurulum

### 1. Dosyaları kalıcı bir yere koyun

Örneğin: `~/autocad-mac-mcp/acad-mcp.lsp` ve `~/autocad-mac-mcp/autocad_mcp_server.py`

### 2. AutoCAD'e LISP'i yükleyin

1. AutoCAD'de `APPLOAD` komutunu çalıştırın ve `acad-mcp.lsp` dosyasını seçip **Load** deyin.
2. Her açılışta otomatik yüklensin isterseniz aynı pencerede dosyayı **Startup Suite** (Başlangıç Paketi) listesine ekleyin.
3. Güvenlik uyarısı çıkarsa klasörü güvenilir yollara ekleyin: `Preferences → Application → Trusted Locations`, ya da komut satırından `TRUSTEDPATHS`.

### 3. Tuş gönderme izni verin

`capture_view` aracı için ayrıca **Ekran Kaydı** izni gerekir (aynı bölümde).

İlk istekte macOS bir izin isteyecek. **Sistem Ayarları → Gizlilik ve Güvenlik → Erişilebilirlik** bölümünde MCP sunucusunu çalıştıran uygulamayı (Claude veya Terminal) açın. Bu izin olmadan AutoCAD'e `MCPRUN` yazdırılamaz. Tuş vuruşu kaybolursa sunucu komutu kendiliğinden yeniden gönderir.

`MCPSTART` artık gerekmiyor. Başlatılacak ya da durdurulacak bir şey yok.

### 4. MCP istemcisine ekleyin

**Claude Desktop** için `~/Library/Application Support/Claude/claude_desktop_config.json` dosyasına şunu ekleyin:

```json
{
  "mcpServers": {
    "autocad": {
      "command": "python3",
      "args": ["/Users/KULLANICI/autocad-mac-mcp/autocad_mcp_server.py"]
    }
  }
}
```

**Claude Code** için:

```bash
claude mcp add autocad -- python3 ~/autocad-mac-mcp/autocad_mcp_server.py
```

## Araçlar

| Araç | İşlev |
|---|---|
| `ping`, `get_drawing_info` | Bağlantıyı kontrol eder, çizim bilgilerini (birim, sınırlar, sayılar) getirir |
| `list_layers`, `create_layer`, `set_current_layer` | Katman yönetimi |
| `draw_line`, `draw_polyline`, `draw_rectangle`, `draw_circle`, `draw_arc` | Geometri çizer |
| `add_text`, `add_mtext`, `add_dimension` | Yazı ve ölçü ekler |
| `list_entities`, `get_entity` | Nesneleri listeler (tip, katman ve pencere filtresiyle; yazıların metni, blokların adı dahil), bir nesnenin DXF verisini getirir |
| `move_entities`, `copy_entities`, `rotate_entities`, `scale_entities` | Nesneleri taşır, kopyalar, döndürür, ölçekler |
| `change_properties`, `delete_entities` | Nesnenin katmanını/rengini değiştirir, nesneyi siler (`dry_run: true` silmeden neyin silineceğini gösterir) |
| `list_blocks`, `insert_block`, `get_block_attributes`, `set_block_attributes` | Blokları listeler, öznitelikleriyle blok ekler, öznitelikleri okur ve değiştirir |
| `add_hatch` | Sınır nesnelerine veya bir iç noktaya tarama ekler (ANSI31, AR-CONC, SOLID…) |
| `offset_entity`, `mirror_entities`, `array_rectangular`, `array_polar` | Ofset, ayna, dikdörtgen ve kutupsal dizi |
| `measure_area` | Kapalı nesnelerin alanını ve çevresini ölçer (m² ve m karşılığıyla) |
| `set_text` | Yazının veya blok özniteliğinin metnini değiştirir |
| `zoom_extents`, `zoom_window`, `capture_view` | Görünümü sığdırır, bir alana yaklaşır, AutoCAD penceresinin ekran görüntüsünü alır |
| `batch` | Birden çok aracı tek seferde çalıştırır. `atomic: true` ilk hatada durur ve her şeyi geri alır; `dry_run: true` yalnız doğrular ve üretilecek LISP'i gösterir |
| `undo` | Bu sunucunun yaptığı son N değişikliği geri alır (her araç çağrısı veya batch bir adımdır) |
| `snapshot_drawing`, `load_dxf` | Açık çizimi (tek AutoCAD çağrısıyla, kaydetmeden) ya da bir ASCII DXF dosyasını (AutoCAD gerekmeden) belleğe yükler |
| `snapshot_query`, `snapshot_summary` | Bellekteki modeli AutoCAD'e dokunmadan sorgular/özetler: tip, katman, blok, yazı, pencere filtresi; uzunluk, kapalı alan, blok öznitelikleri; grup toplamları m / m² |
| `save_drawing` | Çizimi kaydeder |
| `run_command` | Herhangi bir AutoCAD komutunu çalıştırır |
| `execute_lisp` | Serbest AutoLISP kodu çalıştırır |

Açılar derece cinsindendir. Noktalar `[x, y]` veya `[x, y, z]` biçimindedir. Çizim araçları oluşturulan nesnenin **handle**'ını döner; düzenleme araçları bu handle'larla çalışır.

## Güvenlik ve geri alma

- **Çizimi değiştiren her çağrı geri alınabilir.** Köprü çağrıdan önce bir `UNDO Mark` koyar; `undo` aracı `UNDO Back` ile o işarete döner. Yalnız bu sunucunun bu çizimde yaptığı değişiklikler geri alınabilir; işaretten sonra elle bir değişiklik yaptıysanız ya da başka bir oturum çizdiyse `undo` durur ve haber verir. Elle yapılanların da silinmesini istiyorsanız `discard_manual: true` gerekir.
- **Hatalı çağrı iz bırakmaz.** Değişiklik yapan bir çağrı yarıda hata verirse yaptıkları otomatik geri alınır. `atomic: true` ile `batch` için de aynısı geçerli.
- **Var olan dosyanın üzerine yazmaz.** `save_drawing` aynı adda dosya bulursa hata verir; üzerine yazmak için `overwrite: true` gerekir.
- **Oturumlar sırayla çalışır.** Aynı anda birden çok MCP oturumu açıksa istekler birbirini bekler.
- **Yanlış yazılan parametre hata verir**, sessizce yok sayılmaz.
- **Yineleme (redo) yok.** AutoCAD for Mac'te `REDO`, `UNDO Back` sonrasında çalışmıyor; işlemi tekrar yaptırın.
- **Salt okunur mod.** `ACAD_MCP_READ_ONLY=1` ile yalnız çizimi değiştirmeyen araçlar sunulur.
- **Araç işaretleri.** Her araç `readOnlyHint` / `destructiveHint` / `idempotentHint` bildirir; istemciler yıkıcı çağrılardan önce onay isteyebilir.

## Çevrimdışı model (hızlı okuma)

AutoCAD'den nesneleri tek tek istemek yavaş. `snapshot_drawing` açık çizimin tamamını (nesneler, katmanlar, blok tanımları) tek `MCPRUN` ile `~/acad-mcp/snapshot.ndjson` dosyasına döker; çizim kaydedilmez, adı değişmez. `load_dxf` ise verdiğiniz DXF dosyasını okur. İkisi de aynı modeli üretir; `snapshot_query` ve `snapshot_summary` bu modeli anında sorgular.

- Her nesne için hesaplananlar: sınır kutusu, uzunluk (çizgi, yaylı polyline, daire, yay, elips; spline yaklaşık) ve kapalı şekillerin alanı, temizlenmiş MTEXT, blok öznitelikleri.
- Yazı araması büyük/küçük harf duyarsız ve Türkçe uyumlu (I/ı/İ/i).
- DXF: yalnız ASCII (R12–2018); `ANSI_1254` gibi eski kod sayfaları ve `\U+XXXX` kaçışları çözülür. DWG doğrudan okunmaz.
- Model bir anlık kopyadır: çizim değişince yenisini alın. Yanıtlarda kopyanın yaşı yazar.
- `drawing_model.py`, `autocad_mcp_server.py` ile aynı klasörde durmalı.

## Kaynaklar ve hazır komutlar

- Kaynaklar: `acad://drawing/info`, `acad://drawing/layers`, `acad://drawing/blocks` (JSON).
- Hazır komutlar: `metraj`, `cizim_kontrolu`, `oda_alanlari`.
- İstemci `progressToken` verirse uzun beklemelerde `notifications/progress` gönderilir.

## Ayarlar (ortam değişkenleri)

| Değişken | Varsayılan | Açıklama |
|---|---|---|
| `ACAD_MCP_DIR` | `~/acad-mcp` | Köprü klasörü. Değiştirirseniz AutoCAD tarafında da aynı değer görünmelidir. |
| `ACAD_MCP_TIMEOUT` | `30` | Yanıt için beklenecek süre (saniye) |
| `ACAD_MCP_DISABLE_RAW` | — | `1` yapılırsa `execute_lisp` ve `run_command` kapatılır |
| `ACAD_MCP_READ_ONLY` | — | `1` yapılırsa yalnız çizimi değiştirmeyen araçlar sunulur |
| `ACAD_MCP_RESTORE_FOCUS` | — | `1` yapılırsa her işlemden sonra önceki uygulamaya geri dönülür |
| `ACAD_MCP_APP_ID` | `com.autodesk.AutoCAD2027` | Farklı bir AutoCAD sürümü için paket kimliği |

## Bilinmesi gerekenler

- **Her araç çağrısı AutoCAD'i öne getirir** ve komut satırına önce iki kez ESC, sonra `MCPRUN` yazar. Yarım kalmış bir komutunuz varsa iptal olur; Claude çalışırken AutoCAD'de elle komut girmeyin.
- **Yeni açtığınız her çizimde LISP yüklü olmalı.** Bunun en kolay yolu dosyayı Startup Suite'e eklemek. Komut satırında `Unknown command "MCPRUN"` görürseniz LISP o çizimde yüklü değildir.
- **Açık bir iletişim kutusu isteği engeller.** Bu durumda istek zaman aşımına düşer ve iptal edilir.
- **Güvenlik:** `execute_lisp` ve `run_command` AutoCAD içinde istenen her şeyi çalıştırabilir, dosya silmek de buna dahil. İstemiyorsanız `ACAD_MCP_DISABLE_RAW=1` kullanın.
- Kaydedilmemiş bir çizimde `save_drawing` aracına tam yol verilmesi gerekir (`/Users/.../proje.dwg`).

## Testler

`python3 -m unittest discover -s tests` AutoCAD gerektirmeden çalışır (yerine küçük bir taklit kullanılır).
