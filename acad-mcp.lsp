;;; ==========================================================================
;;;  acad-mcp.lsp  -  AutoCAD 2027 for Mac  <->  MCP kopru (AutoLISP tarafi)
;;; ==========================================================================
;;;  AutoCAD for Mac'te ActiveX/.NET/soket yoktur. Bu yuzden kopru dosya
;;;  tabanlidir:
;;;    MCP sunucusu  ->  ~/acad-mcp/req-<id>.lsp   (tek bir LISP ifadesi)
;;;    AutoCAD       ->  ~/acad-mcp/res-<id>.json  (sonuc, JSON)
;;;
;;;  Komutlar:
;;;    MCPRUN     Bekleyen istekleri isler ve biter. Elle yazmaniz gerekmez;
;;;               MCP sunucusu her istekte bu komutu AutoCAD'e yazdirir.
;;;    MCPSTATUS  Kopru klasorunu ve surumu yazar.
;;;
;;;  Klasor: ACAD_MCP_DIR ortam degiskeni, yoksa $HOME/acad-mcp
;;; ==========================================================================

(setq mcp:*version* "1.2.1")
(setq mcp:*err* nil)
(setq mcp:*marked* nil)
(setq mcp:*undo* nil)   ; isaretler, en yenisi basta: (kimlik UNDOMARKS elle-degisiklik son-durum)
;; Bu yuklemeye ozgu kimlik: cizim kapatilip acilinca degisir, boylece sunucu
;; eski geri alma isaretlerine guvenmez.
(setq mcp:*sid* (strcat (rtos (getvar "DATE") 2 8) "-" (itoa (getvar "MILLISECS"))))

;;; --------------------------------------------------------------------------
;;;  Klasor / dosya yardimcilari
;;; --------------------------------------------------------------------------

(defun mcp:home (/ h d)
  (cond
    ((and (setq h (getenv "HOME")) (/= h "")) h)
    ((setq d (getvar "MYDOCUMENTSPREFIX"))
     (vl-filename-directory (vl-string-right-trim "/" d)))
    (T "/tmp")))

(defun mcp:dir (/ d)
  (if (and (setq d (getenv "ACAD_MCP_DIR")) (/= d ""))
    (vl-string-right-trim "/" d)
    (strcat (mcp:home) "/acad-mcp")))

(defun mcp:ensure-dir (/ d)
  (setq d (mcp:dir))
  (if (not (vl-file-directory-p d))
    (vl-catch-all-apply 'vl-mkdir (list d)))
  (vl-file-directory-p d))

(defun mcp:open (path mode / f)
  ;; AutoCAD 2021+ UTF-8 destekler; desteklenmezse kodlamasiz ac.
  (setq f (vl-catch-all-apply 'open (list path mode "utf8")))
  (if (or (vl-catch-all-error-p f) (null f))
    (setq f (open path mode)))
  f)

(defun mcp:read-file (path / f line acc)
  (if (setq f (mcp:open path "r"))
    (progn
      (setq acc "")
      (while (setq line (read-line f))
        (setq acc (strcat acc line "\n")))
      (close f)
      acc)))

(defun mcp:write-file (path text / f)
  (if (setq f (mcp:open path "w"))
    (progn (princ text f) (close f) T)))

;;; --------------------------------------------------------------------------
;;;  Hata ve veri yardimcilari
;;; --------------------------------------------------------------------------

;; Anlamli bir hata mesajiyla istegi iptal eder.
(defun mcp:fail (msg)
  (setq mcp:*err* msg)
  (exit))

;; JSON nesnesi / dizisi isaretleri:
;;   (mcp:obj (list (cons "anahtar" deger) ...))  ->  {"anahtar": deger}
;;   (mcp:arr (list a b c))                         ->  [a, b, c]
(defun mcp:obj (pairs) (cons "%obj" pairs))
(defun mcp:arr (lst) (cons "%arr" lst))
(defun mcp:bool (x) (if x T 'mcp:false))

(defun mcp:handle (e) (cdr (assoc 5 (entget e))))
(defun mcp:rad (deg) (* pi (/ (float deg) 180.0)))

(defun mcp:pt (p)
  (if (= (length p) 2)
    (list (float (car p)) (float (cadr p)) 0.0)
    (list (float (car p)) (float (cadr p)) (float (caddr p)))))

;; Komutlara verilen noktalar gecerli UCS'e gore yorumlanir; API ise dunya
;; (WCS) koordinati kullanir. Komut cagrilarinda bu donusumu kullanin.
(defun mcp:upt (p) (trans (mcp:pt p) 0 1))

(defun mcp:lay (layer)
  (if (and layer (/= layer "")) (list (cons 8 layer))))

(defun mcp:setdxf (d code val)
  (if (assoc code d)
    (subst (cons code val) (assoc code d) d)
    (append d (list (cons code val)))))

(defun mcp:make (dxf)
  (if (entmake dxf)
    (mcp:handle (entlast))
    (mcp:fail "Nesne olusturulamadi (entmake basarisiz).")))

(defun mcp:ent (h / e)
  (if (and (setq e (handent h)) (entget e))
    e
    (mcp:fail (strcat "Nesne bulunamadi: " h))))

(defun mcp:ss (handles / ss)
  (setq ss (ssadd))
  (foreach h handles (ssadd (mcp:ent h) ss))
  ss)

;; Komut calistirirken OSMODE/CMDECHO/FILEDIA'yi gecici kapatir, hata olsa
;; bile geri yukler.
(defun mcp:with-cmd (fn / os ce fd r)
  (setq os (getvar "OSMODE") ce (getvar "CMDECHO") fd (getvar "FILEDIA"))
  (setvar "OSMODE" 0)
  (setvar "CMDECHO" 0)
  (setvar "FILEDIA" 0)
  (setq r (vl-catch-all-apply fn nil))
  (if (> (getvar "CMDACTIVE") 0) (vl-catch-all-apply 'command nil))
  (setvar "OSMODE" os)
  (setvar "CMDECHO" ce)
  (setvar "FILEDIA" fd)
  (if (vl-catch-all-error-p r)
    (mcp:fail (if mcp:*err* mcp:*err* (vl-catch-all-error-message r)))
    r))

;; entlast'tan sonra olusan tum nesnelerin handle listesi
(defun mcp:handles-after (marker / e out)
  (setq e (if marker (entnext marker) (entnext)))
  (while e
    (setq out (cons (mcp:handle e) out)
          e   (entnext e)))
  (reverse out))

;;; --------------------------------------------------------------------------
;;;  JSON serilestirme
;;; --------------------------------------------------------------------------

(defun mcp:json-str (s / out)
  (setq out "")
  (foreach c (vl-string->list s)
    (setq out
      (strcat out
        (cond ((= c 34) "\\\"")
              ((= c 92) "\\\\")
              ((= c 10) "\\n")
              ((= c 13) "\\r")
              ((= c 9)  "\\t")
              ((< c 32) " ")
              (T (chr c))))))
  (strcat "\"" out "\""))

(defun mcp:json-num (n / s)
  (setq s (rtos n 2 8))
  (cond ((= (substr s 1 1) ".")  (setq s (strcat "0" s)))
        ((= (substr s 1 2) "-.") (setq s (strcat "-0" (substr s 2)))))
  (if (= (substr s (strlen s)) ".") (setq s (strcat s "0")))
  s)

(defun mcp:join (lst sep / out)
  (if lst
    (progn
      (setq out (car lst))
      (foreach x (cdr lst) (setq out (strcat out sep x)))
      out)
    ""))

(defun mcp:json (x / i out)
  (cond
    ((null x) "null")
    ((eq x T) "true")
    ((eq x 'mcp:false) "false")
    ((= (type x) 'INT)  (itoa x))
    ((= (type x) 'REAL) (mcp:json-num x))
    ((= (type x) 'STR)  (mcp:json-str x))
    ((= (type x) 'SYM)  (mcp:json-str (vl-symbol-name x)))
    ((= (type x) 'ENAME)
     (mcp:json-str (if (entget x) (mcp:handle x) (vl-prin1-to-string x))))
    ((= (type x) 'PICKSET)
     (setq i 0)
     (while (< i (sslength x))
       (setq out (cons (mcp:json (ssname x i)) out) i (1+ i)))
     (strcat "[" (mcp:join (reverse out) ",") "]"))
    ((and (listp x) (equal (car x) "%obj"))
     (strcat "{"
       (mcp:join
         (mapcar '(lambda (p)
                    (strcat (mcp:json-str (if (= (type (car p)) 'STR)
                                            (car p)
                                            (vl-prin1-to-string (car p))))
                            ":" (mcp:json (cdr p))))
                 (cdr x))
         ",")
       "}"))
    ((and (listp x) (equal (car x) "%arr"))
     (strcat "[" (mcp:join (mapcar 'mcp:json (cdr x)) ",") "]"))
    ;; nokta ciftleri (8 . "0") -> [8,"0"]
    ((and (listp x) (cdr x) (atom (cdr x)))
     (strcat "[" (mcp:json (car x)) "," (mcp:json (cdr x)) "]"))
    ((listp x)
     (strcat "[" (mcp:join (mapcar 'mcp:json x) ",") "]"))
    (T (mcp:json-str (vl-prin1-to-string x)))))

;;; --------------------------------------------------------------------------
;;;  MCP araclarinin cagirdigi API
;;; --------------------------------------------------------------------------

(defun mcp:ping ()
  (mcp:obj
    (list (cons "bridge"  mcp:*version*)
          (cons "acadver" (getvar "ACADVER"))
          (cons "drawing" (getvar "DWGNAME")))))

(defun mcp:tblcount (tbl / r n)
  (setq n 0 r (tblnext tbl T))
  (while r (setq n (1+ n) r (tblnext tbl)))
  n)

(defun mcp:info (/ ss u)
  (setq ss (ssget "_X")
        u  (getvar "INSUNITS"))
  (mcp:obj
    (list (cons "drawing"      (getvar "DWGNAME"))
          (cons "folder"       (getvar "DWGPREFIX"))
          (cons "saved_once"   (mcp:bool (= (getvar "DWGTITLED") 1)))
          (cons "modified"     (mcp:bool (/= (getvar "DBMOD") 0)))
          (cons "insunits"     u)
          (cons "units"        (cond ((= u 0) "unitless") ((= u 1) "inches")
                                     ((= u 2) "feet") ((= u 4) "millimeters")
                                     ((= u 5) "centimeters") ((= u 6) "meters")
                                     (T "other")))
          (cons "current_layer" (getvar "CLAYER"))
          (cons "extmin"       (getvar "EXTMIN"))
          (cons "extmax"       (getvar "EXTMAX"))
          (cons "entity_count" (if ss (sslength ss) 0))
          (cons "layer_count"  (mcp:tblcount "LAYER"))
          (cons "block_count"  (mcp:tblcount "BLOCK"))
          (cons "acadver"      (getvar "ACADVER")))))

;;; ---- Katmanlar ----

(defun mcp:layers (/ r c f cl out)
  (setq cl (strcase (getvar "CLAYER"))
        r  (tblnext "LAYER" T))
  (while r
    (setq c (cdr (assoc 62 r))
          f (cdr (assoc 70 r)))
    (setq out
      (cons
        (mcp:obj
          (list (cons "name"     (cdr (assoc 2 r)))
                (cons "color"    (abs c))
                (cons "on"       (mcp:bool (>= c 0)))
                (cons "frozen"   (mcp:bool (= 1 (logand f 1))))
                (cons "locked"   (mcp:bool (= 4 (logand f 4))))
                (cons "linetype" (cdr (assoc 6 r)))
                (cons "current"  (mcp:bool (= cl (strcase (cdr (assoc 2 r))))))))
        out))
    (setq r (tblnext "LAYER")))
  (mcp:arr (reverse out)))

(defun mcp:load-ltype (lt)
  (mcp:with-cmd
    (function (lambda () (command "_.-LINETYPE" "_L" lt "acad.lin" "")))))

(defun mcp:layer-make (name color ltype / e d status)
  (if (not (snvalid name)) (mcp:fail (strcat "Gecersiz katman adi: " name)))
  (if (= ltype "") (setq ltype nil))
  (if (and ltype (not (tblsearch "LTYPE" ltype)))
    (progn
      (vl-catch-all-apply 'mcp:load-ltype (list ltype))
      (setq mcp:*err* nil)
      (if (not (tblsearch "LTYPE" ltype))
        (mcp:fail (strcat "Cizgi tipi yuklenemedi: " ltype)))))
  (if (setq e (tblobjname "LAYER" name))
    (progn
      (setq d (entget e))
      (if color (setq d (mcp:setdxf d 62 color)))
      (if ltype (setq d (mcp:setdxf d 6 ltype)))
      (entmod d)
      (setq status "updated"))
    (progn
      (if (not (entmake
                 (list '(0 . "LAYER")
                       '(100 . "AcDbSymbolTableRecord")
                       '(100 . "AcDbLayerTableRecord")
                       (cons 2 name)
                       '(70 . 0)
                       (cons 62 (if color color 7))
                       (cons 6 (if ltype ltype "Continuous")))))
        (mcp:fail (strcat "Katman olusturulamadi: " name)))
      (setq status "created")))
  (mcp:obj (list (cons "name" name) (cons "status" status))))

(defun mcp:layer-set (name)
  (if (not (tblsearch "LAYER" name)) (mcp:fail (strcat "Katman yok: " name)))
  (setvar "CLAYER" name)
  name)

;;; ---- Cizim ----

(defun mcp:line (p1 p2 layer)
  (mcp:make
    (append (list '(0 . "LINE")) (mcp:lay layer)
            (list (cons 10 (mcp:pt p1)) (cons 11 (mcp:pt p2))))))

(defun mcp:pline (pts closed layer)
  (if (< (length pts) 2) (mcp:fail "En az 2 nokta gerekli."))
  (mcp:make
    (append
      (list '(0 . "LWPOLYLINE") '(100 . "AcDbEntity"))
      (mcp:lay layer)
      (list '(100 . "AcDbPolyline")
            (cons 90 (length pts))
            (cons 70 (if closed 1 0))
            (cons 38 (caddr (mcp:pt (car pts)))))
      (mapcar '(lambda (p) (list 10 (float (car p)) (float (cadr p)))) pts))))

(defun mcp:rect (c1 c2 layer / x1 y1 x2 y2)
  (setq x1 (car c1) y1 (cadr c1) x2 (car c2) y2 (cadr c2))
  (mcp:pline (list (list x1 y1) (list x2 y1) (list x2 y2) (list x1 y2)) T layer))

(defun mcp:circle (c r layer)
  (mcp:make
    (append (list '(0 . "CIRCLE")) (mcp:lay layer)
            (list (cons 10 (mcp:pt c)) (cons 40 (float r))))))

(defun mcp:arc (c r a1 a2 layer)
  (mcp:make
    (append (list '(0 . "ARC")) (mcp:lay layer)
            (list (cons 10 (mcp:pt c)) (cons 40 (float r))
                  (cons 50 (mcp:rad a1)) (cons 51 (mcp:rad a2))))))

(defun mcp:text (p s h rot layer)
  (mcp:make
    (append (list '(0 . "TEXT")) (mcp:lay layer)
            (list (cons 10 (mcp:pt p))
                  (cons 40 (float (if h h (getvar "TEXTSIZE"))))
                  (cons 1 s)
                  (cons 50 (mcp:rad (if rot rot 0)))
                  (cons 7 (getvar "TEXTSTYLE"))))))

(defun mcp:mtext-chunks (s / r)
  (while (> (strlen s) 250)
    (setq r (cons (cons 3 (substr s 1 250)) r)
          s (substr s 251)))
  (reverse (cons (cons 1 s) r)))

(defun mcp:mtext (p s h w layer)
  (mcp:make
    (append (list '(0 . "MTEXT") '(100 . "AcDbEntity"))
            (mcp:lay layer)
            (list '(100 . "AcDbMText")
                  (cons 10 (mcp:pt p))
                  (cons 40 (float (if h h (getvar "TEXTSIZE"))))
                  (cons 41 (float (if w w 0)))
                  '(71 . 1)
                  (cons 7 (getvar "TEXTSTYLE")))
            (mcp:mtext-chunks s))))

(defun mcp:dim (kind p1 p2 dp / marker)
  (setq marker (entlast))
  (mcp:with-cmd
    (function
      (lambda ()
        (command (if (= kind "aligned") "_.DIMALIGNED" "_.DIMLINEAR")
                 (mcp:upt p1) (mcp:upt p2) (mcp:upt dp)))))
  (if (equal marker (entlast)) (mcp:fail "Olcu olusturulamadi."))
  (mcp:handle (entlast)))

;;; ---- Sorgu ----

;; win: nil veya (alt-sol ust-sag) - nesnenin ekleme/ilk noktasi (DXF 10)
;; bu pencerenin icindeyse secilir.
(defun mcp:list (etype layer limit win / flt ss n i d ty out p1 p2)
  (if (and etype (/= etype "")) (setq flt (cons (cons 0 (strcase etype)) flt)))
  (if (and layer (/= layer "")) (setq flt (cons (cons 8 layer) flt)))
  (if win
    (setq p1 (mcp:pt (car win)) p2 (mcp:pt (cadr win))
          flt (append flt
                (list '(-4 . ">=,>=,*")
                      (list 10 (min (car p1) (car p2)) (min (cadr p1) (cadr p2)) 0.0)
                      '(-4 . "<=,<=,*")
                      (list 10 (max (car p1) (car p2)) (max (cadr p1) (cadr p2)) 0.0)))))
  (setq ss (if flt (ssget "_X" flt) (ssget "_X"))
        n  (if ss (sslength ss) 0)
        i  0)
  (if (or (null limit) (<= limit 0)) (setq limit 200))
  (while (and (< i n) (< i limit))
    (setq d (entget (ssname ss i)) ty (cdr (assoc 0 d)))
    (setq out
      (cons (mcp:obj
              (append
                (list (cons "handle" (cdr (assoc 5 d)))
                      (cons "type"   ty)
                      (cons "layer"  (cdr (assoc 8 d)))
                      (cons "space"  (cdr (assoc 410 d))))
                (if (assoc 10 d) (list (cons "point" (cdr (assoc 10 d)))))
                (if (member ty '("TEXT" "MTEXT")) (list (cons "text" (cdr (assoc 1 d)))))
                (if (= ty "INSERT") (list (cons "block" (cdr (assoc 2 d)))))))
            out))
    (setq i (1+ i)))
  (mcp:obj (list (cons "total" n)
                 (cons "returned" (length out))
                 (cons "entities" (mcp:arr (reverse out))))))

(defun mcp:get (h / d)
  (setq d (entget (mcp:ent h)))
  (mcp:obj (list (cons "handle" h)
                 (cons "type"   (cdr (assoc 0 d)))
                 (cons "layer"  (cdr (assoc 8 d)))
                 (cons "dxf"    (mcp:arr (vl-remove-if '(lambda (p) (= (car p) -1)) d))))))

;;; ---- Duzenleme ----

;; Geri alma isareti: degistiren her istekten once konur. Sunucunun undo araci
;; UNDO Back ile bu isarete doner. UNDO kapaliysa / "One" modundaysa nil.
;; id: isareti koyan sunucunun verdigi kimlik (hangi oturumun islemi oldugu bilinsin).
(defun mcp:mark (id / uc manual)
  (setq uc (getvar "UNDOCTL"))
  (if (and (= 1 (logand uc 1)) (= 0 (logand uc 2)))
    (progn
      (mcp:undo-prune)
      (setq manual (mcp:manual-edit))
      (mcp:with-cmd (function (lambda () (command "_.UNDO" "_M"))))
      (setq mcp:*undo* (cons (list id (getvar "UNDOMARKS") manual nil) mcp:*undo*)
            mcp:*marked* T))
    nil))

;; Geri alinmis (artik AutoCAD'de bulunmayan) isaretleri listeden dusurur.
(defun mcp:undo-prune ()
  (while (and mcp:*undo* (> (cadr (car mcp:*undo*)) (getvar "UNDOMARKS")))
    (setq mcp:*undo* (cdr mcp:*undo*))))

;; Son MCP isleminden sonra cizim elle degismis mi?
(defun mcp:manual-edit ()
  (and mcp:*undo* (/= (cadddr (car mcp:*undo*)) (mcp:state))))

;; Degistiren istek bitince cizimin durumunu isarete yazar.
(defun mcp:mark-done (/ m)
  (setq m (car mcp:*undo*))
  (setq mcp:*undo* (cons (list (car m) (cadr m) (caddr m) (mcp:state)) (cdr mcp:*undo*))))

;; Son n isaret, en yenisi basta. manual: o isarete donmek elle yapilan bir isi siler.
(defun mcp:undo-check (n / m manual out)
  (mcp:undo-prune)
  (setq m mcp:*undo* manual (mcp:manual-edit))
  (while (and m (> n 0))
    (setq out    (cons (mcp:obj (list (cons "id" (car (car m))) (cons "manual" (mcp:bool manual)))) out)
          manual (caddr (car m))
          m      (cdr m)
          n      (1- n)))
  (mcp:arr (reverse out)))

;; Cizimin ozeti (nesneler + katmanlar): herhangi bir nesne eklenir, silinir veya degisirse degisir.
(defun mcp:hash-num (x)
  (setq h (rem (+ (* h 31.0) x) 1000000007.0)))

(defun mcp:hash-dxf (d / v)
  (foreach p d
    (setq v (cdr p))
    (cond ((numberp v) (mcp:hash-num v))
          ((= (type v) 'STR) (foreach c (vl-string->list v) (mcp:hash-num c)))
          ((= (type v) 'LIST) (foreach c v (if (numberp c) (mcp:hash-num c)))))))

(defun mcp:state (/ h e r)
  (setq h 0.0 e (entnext) r (tblnext "LAYER" T))
  (while e (mcp:hash-dxf (entget e)) (setq e (entnext e)))
  (while r (mcp:hash-dxf r) (setq r (tblnext "LAYER")))
  h)

;; Silmeden once onizleme: handle'larin neye karsilik geldigini doner, dokunmaz.
(defun mcp:describe (handles / e d out)
  (foreach h handles
    (setq e (handent h) d (if e (entget e)))
    (setq out
      (cons
        (if d
          (mcp:obj (list (cons "handle" h) (cons "exists" T)
                         (cons "type" (cdr (assoc 0 d))) (cons "layer" (cdr (assoc 8 d)))))
          (mcp:obj (list (cons "handle" h) (cons "exists" 'mcp:false))))
        out)))
  (mcp:arr (reverse out)))

(defun mcp:delete (handles / n)
  (setq n 0)
  (foreach h handles (entdel (mcp:ent h)) (setq n (1+ n)))
  n)

(defun mcp:move (handles from to / ss)
  (setq ss (mcp:ss handles))
  (mcp:with-cmd (function (lambda () (command "_.MOVE" ss "" (mcp:upt from) (mcp:upt to)))))
  (sslength ss))

(defun mcp:copy (handles from to / ss marker cm)
  (setq ss (mcp:ss handles) marker (entlast) cm (getvar "COPYMODE"))
  (if cm (setvar "COPYMODE" 1))
  (vl-catch-all-apply
    'mcp:with-cmd
    (list (function (lambda () (command "_.COPY" ss "" (mcp:upt from) (mcp:upt to))))))
  (if cm (setvar "COPYMODE" cm))
  (if mcp:*err* (mcp:fail mcp:*err*))
  (mcp:arr (mcp:handles-after marker)))

(defun mcp:rotate (handles base angle / ss)
  (setq ss (mcp:ss handles))
  (mcp:with-cmd (function (lambda () (command "_.ROTATE" ss "" (mcp:upt base) angle))))
  (sslength ss))

(defun mcp:scale (handles base factor / ss)
  (setq ss (mcp:ss handles))
  (mcp:with-cmd (function (lambda () (command "_.SCALE" ss "" (mcp:upt base) factor))))
  (sslength ss))

(defun mcp:chprop (handles layer color / e d n)
  (setq n 0)
  (foreach h handles
    (setq e (mcp:ent h) d (entget e))
    (if (and layer (/= layer "")) (setq d (mcp:setdxf d 8 layer)))
    (if color (setq d (mcp:setdxf d 62 color)))
    (if (not (entmod d)) (mcp:fail (strcat "Degistirilemedi: " h)))
    (entupd e)
    (setq n (1+ n)))
  n)

;;; ---- Bloklar ----

(defun mcp:block-count (n / ss)
  (setq ss (ssget "_X" (list '(0 . "INSERT") (cons 2 n))))
  (if ss (sslength ss) 0))

;; Isimli (anonim olmayan, xref olmayan) bloklar. pattern: wcmatch deseni.
(defun mcp:blocks (pattern / r n f out)
  (setq r (tblnext "BLOCK" T))
  (while r
    (setq n (cdr (assoc 2 r)) f (cdr (assoc 70 r)))
    (if (and (not (wcmatch n "`**"))
             (= 0 (logand f 4))
             (or (null pattern) (= pattern "") (wcmatch (strcase n) (strcase pattern))))
      (setq out (cons (mcp:obj (list (cons "name" n)
                                     (cons "has_attributes" (mcp:bool (= 2 (logand f 2))))
                                     (cons "count" (mcp:block-count n))))
                      out)))
    (setq r (tblnext "BLOCK")))
  (mcp:arr (reverse out)))

;; Blok tanimindaki noktayi ekleme noktasina gore donustur (tek tip olcek).
(defun mcp:xf (p base ip s r / x y)
  (setq x (* s (- (car p) (car base)))
        y (* s (- (cadr p) (cadr base))))
  (list (+ (car ip) (- (* x (cos r)) (* y (sin r))))
        (+ (cadr ip) (+ (* x (sin r)) (* y (cos r))))
        (caddr ip)))

;; attrs: (("ETIKET" "deger") ...) - verilmeyen etiketler varsayilan degerini alir.
(defun mcp:insert (name p s rot layer attrs / bd base ip r e d defs tag v f)
  (if (not (setq bd (tblsearch "BLOCK" name))) (mcp:fail (strcat "Blok yok: " name)))
  (setq base (cdr (assoc 10 bd))
        ip   (mcp:pt p)
        s    (if s (float s) 1.0)
        r    (mcp:rad (if rot rot 0))
        e    (cdr (assoc -2 bd)))
  (while e
    (setq d (entget e))
    (if (and (= (cdr (assoc 0 d)) "ATTDEF") (= 0 (logand (cdr (assoc 70 d)) 2)))
      (setq defs (cons d defs)))
    (setq e (entnext e)))
  (if (not (entmake (append (list '(0 . "INSERT")) (mcp:lay layer)
                            (list (cons 2 name) (cons 10 ip)
                                  (cons 41 s) (cons 42 s) (cons 43 s) (cons 50 r))
                            (if defs '((66 . 1))))))
    (mcp:fail (strcat "Blok eklenemedi: " name)))
  (foreach d (reverse defs)
    (setq tag (cdr (assoc 2 d))
          v   (cadr (assoc (strcase tag) attrs))
          f   (cdr (assoc 70 d)))
    (entmake
      (append
        (list '(0 . "ATTRIB"))
        (mcp:lay layer)
        (list (cons 10 (mcp:xf (cdr (assoc 10 d)) base ip s r))
              (cons 11 (mcp:xf (if (assoc 11 d) (cdr (assoc 11 d)) (cdr (assoc 10 d))) base ip s r))
              (cons 40 (* s (cdr (assoc 40 d))))
              (cons 1 (if v v (cdr (assoc 1 d))))
              (cons 2 tag)
              (cons 70 f)
              (cons 50 (+ r (if (assoc 50 d) (cdr (assoc 50 d)) 0.0)))
              (cons 41 (if (assoc 41 d) (cdr (assoc 41 d)) 1.0))
              (cons 7 (if (assoc 7 d) (cdr (assoc 7 d)) "Standard"))
              (cons 72 (if (assoc 72 d) (cdr (assoc 72 d)) 0))
              (cons 74 (if (assoc 74 d) (cdr (assoc 74 d)) 0))))))
  (if defs (entmake '((0 . "SEQEND"))))
  (mcp:handle (entlast)))

(defun mcp:attribs (h / e d out)
  (setq e (mcp:ent h))
  (if (/= (cdr (assoc 0 (entget e))) "INSERT") (mcp:fail (strcat h " bir blok degil.")))
  (setq e (entnext e))
  (while (and e (= (cdr (assoc 0 (setq d (entget e)))) "ATTRIB"))
    (setq out (cons (cons (cdr (assoc 2 d)) (cdr (assoc 1 d))) out)
          e   (entnext e)))
  (mcp:obj (reverse out)))

(defun mcp:set-attribs (h attrs / e d v n)
  (setq e (mcp:ent h) n 0)
  (if (/= (cdr (assoc 0 (entget e))) "INSERT") (mcp:fail (strcat h " bir blok degil.")))
  (setq e (entnext e))
  (while (and e (= (cdr (assoc 0 (setq d (entget e)))) "ATTRIB"))
    (if (setq v (cadr (assoc (strcase (cdr (assoc 2 d))) attrs)))
      (progn (entmod (subst (cons 1 v) (assoc 1 d) d)) (setq n (1+ n))))
    (setq e (entnext e)))
  (entupd (mcp:ent h))
  n)

;;; ---- Tarama, ofset, ayna, dizi ----

;; handles: sinir nesneleri; yoksa pt: kapali alanin ic noktasi.
(defun mcp:hatch (handles pt pattern scale angle layer / ss marker new)
  (setq marker (entlast)
        pattern (if (and pattern (/= pattern "")) pattern "ANSI31"))
  (if handles (setq ss (mcp:ss handles)))
  (if (and (null ss) (null pt)) (mcp:fail "Sinir nesneleri (handles) veya ic nokta (point) gerekli."))
  (mcp:with-cmd
    (function
      (lambda ()
        (if ss
          (progn
            (command "_.-HATCH" "_P")
            (if (= (strcase pattern) "SOLID")
              (command "_S")
              (command pattern (if scale scale 1.0) (if angle angle 0)))
            (command "_S" ss "" ""))
          (progn
            ;; Ic nokta secimi yalniz ekranda gorunen alanda calisir:
            ;; noktayi gecici olarak ekranin ortasina al, sonra eski gorunume don.
            (command "_.ZOOM" "_C" (mcp:upt pt) (getvar "VIEWSIZE"))
            (command "_.-HATCH" "_P")
            (if (= (strcase pattern) "SOLID")
              (command "_S")
              (command pattern (if scale scale 1.0) (if angle angle 0)))
            (command (mcp:upt pt) "")
            (if (> (getvar "CMDACTIVE") 0) (command))
            (command "_.ZOOM" "_P"))))))
  ;; Yalniz gercekten var olan HATCH nesnelerini say
  (setq new (vl-remove-if-not
              (function (lambda (h / e) (and (setq e (handent h)) (entget e)
                                             (= (cdr (assoc 0 (entget e))) "HATCH"))))
              (mcp:handles-after marker)))
  (if (null new) (mcp:fail "Tarama olusmadi (sinir kapali mi, nokta kapali bir alanin icinde mi?)."))
  (if (and layer (/= layer "")) (mcp:chprop new layer nil))
  (mcp:arr new))

(defun mcp:offset (h dist side / e marker new)
  (setq e (mcp:ent h) marker (entlast))
  (mcp:with-cmd
    (function (lambda () (command "_.OFFSET" dist e (mcp:upt side) ""))))
  (setq new (mcp:handles-after marker))
  (if (null new) (mcp:fail "Ofset olusmadi."))
  (mcp:arr new))

(defun mcp:mirror (handles p1 p2 keep / ss marker)
  (setq ss (mcp:ss handles) marker (entlast))
  (mcp:with-cmd
    (function (lambda ()
      (command "_.MIRROR" ss "" (mcp:upt p1) (mcp:upt p2) (if keep "_N" "_Y")))))
  ;; Kaynak silinse de (keep=nil) yansitilan nesneler yeni handle alir.
  (mcp:arr (mcp:handles-after marker)))

;; Dikdortgen dizi: her konum icin tekli COPY.
(defun mcp:array-rect (handles rows cols dy dx / ss marker cm pts i j)
  (setq ss (mcp:ss handles) marker (entlast) cm (getvar "COPYMODE"))
  (setq i 0)
  (while (< i rows)
    (setq j 0)
    (while (< j cols)
      (if (or (> i 0) (> j 0))
        (setq pts (cons (trans (list (* j dx) (* i dy) 0.0) 0 1 T) pts)))
      (setq j (1+ j)))
    (setq i (1+ i)))
  (if (null pts) (mcp:fail "En az 2 satir veya sutun gerekli."))
  ;; Her kopya icin ayri tekli COPY (Mac'te coklu COPY yalniz ilk noktayi aliyor).
  (if cm (setvar "COPYMODE" 1))
  (vl-catch-all-apply
    'mcp:with-cmd
    (list (function (lambda ()
      (foreach p (reverse pts)
        (command "_.COPY" ss "" '(0.0 0.0 0.0) p))))))
  (if cm (setvar "COPYMODE" cm))
  (if mcp:*err* (mcp:fail mcp:*err*))
  (mcp:arr (mcp:handles-after marker)))

;; Kutupsal dizi: ROTATE komutunun Copy secenegiyle.
(defun mcp:array-polar (handles center n total / ss marker step k)
  (if (< n 2) (mcp:fail "En az 2 adet gerekli."))
  (setq ss (mcp:ss handles) marker (entlast)
        total (if total (float total) 360.0)
        step (if (equal total 360.0 1e-9) (/ total n) (/ total (1- n)))
        k 1)
  (while (< k n)
    (mcp:with-cmd
      (function (lambda () (command "_.ROTATE" ss "" (mcp:upt center) "_C" (* k step)))))
    (setq k (1+ k)))
  (mcp:arr (mcp:handles-after marker)))

;;; ---- Olcum ve yazi ----

(defun mcp:unit-m (/ u)
  (setq u (getvar "INSUNITS"))
  (cond ((= u 1) 0.0254) ((= u 2) 0.3048) ((= u 4) 0.001)
        ((= u 5) 0.01) ((= u 6) 1.0) (T nil)))

(defun mcp:area (handles / e d out a p k)
  (setq k (mcp:unit-m))
  (foreach h handles
    (setq e (mcp:ent h) d (entget e))
    (mcp:with-cmd (function (lambda () (command "_.AREA" "_O" e))))
    (setq a (getvar "AREA") p (getvar "PERIMETER"))
    (setq out (cons (mcp:obj
                      (append
                        (list (cons "handle" h) (cons "type" (cdr (assoc 0 d)))
                              (cons "layer" (cdr (assoc 8 d)))
                              (cons "area" a) (cons "perimeter" p))
                        (if k (list (cons "area_m2" (* a k k)) (cons "perimeter_m" (* p k))))))
                    out)))
  (mcp:arr (reverse out)))

(defun mcp:set-text (h s / e d ty)
  (setq e (mcp:ent h) d (entget e) ty (cdr (assoc 0 d)))
  (if (not (member ty '("TEXT" "MTEXT" "ATTRIB" "ATTDEF")))
    (mcp:fail (strcat h " bir yazi nesnesi degil (" ty ").")))
  (if (= ty "MTEXT")
    (setq d (append (vl-remove-if '(lambda (p) (member (car p) '(1 3))) d)
                    (mcp:mtext-chunks s)))
    (setq d (subst (cons 1 s) (assoc 1 d) d)))
  (if (not (entmod d)) (mcp:fail "Yazi degistirilemedi."))
  (entupd e)
  h)

;;; ---- Toplu islem ----

(defun mcp:try (form / r e out)
  (setq mcp:*err* nil
        r (vl-catch-all-apply 'eval (list form)))
  (setq out
    (if (or (vl-catch-all-error-p r) mcp:*err*)
      (mcp:obj (list (cons "ok" 'mcp:false)
                     (cons "error" (if mcp:*err* mcp:*err* (vl-catch-all-error-message r)))))
      (mcp:obj (list (cons "ok" T) (cons "result" r)))))
  ;; Hata bu adimda raporlandi; toplu islemin genel sonucunu bozmasin.
  (setq mcp:*err* nil)
  out)

;; Atomik toplu islem: ilk hatada durur, kalan adimlari "skipped" isaretler.
;; Geri sarma (UNDO Back) sunucu tarafindan yapilir.
(defun mcp:batch-atomic (forms / out r stop)
  (foreach f forms
    (if stop
      (setq out (cons (mcp:obj (list (cons "ok" 'mcp:false) (cons "skipped" T))) out))
      (progn
        (setq r (mcp:try f))
        (if (equal (cdr (assoc "ok" (cdr r))) 'mcp:false) (setq stop T))
        (setq out (cons r out)))))
  (mcp:arr (reverse out)))

;;; ---- Anlik kopya (snapshot) ----
;; Cizimdeki tum nesneleri (ve istenirse blok tanimlarini) satir basina bir
;; JSON kaydi olarak dosyaya doker. Cizim kaydedilmez, adi degismez.
;;   ["H", {ust bilgi}]   ["L", katman kaydi]   ["B", blok adi, blok kaydi]
;;   ["E", blok adi veya null, entget listesi]
(defun mcp:snap-write (f rec) (write-line (mcp:json rec) f))

(defun mcp:snapshot (path blocks / f e n nb r name ok)
  (if (not (and path (/= path ""))) (setq path (strcat (mcp:dir) "/snapshot.ndjson")))
  (if (not (setq f (mcp:open path "w"))) (mcp:fail (strcat "Dosya yazilamadi: " path)))
  (setq n 0 nb 0)
  (setq ok
    (vl-catch-all-apply
      (function
        (lambda ()
          (mcp:snap-write f
            (mcp:arr (list "H"
              (mcp:obj (list (cons "dwg" (getvar "DWGNAME"))
                             (cons "prefix" (getvar "DWGPREFIX"))
                             (cons "insunits" (getvar "INSUNITS"))
                             (cons "sid" mcp:*sid*)
                             (cons "cdate" (getvar "CDATE"))
                             (cons "acadver" (getvar "ACADVER")))))))
          (setq r (tblnext "LAYER" T))
          (while r (mcp:snap-write f (mcp:arr (list "L" r))) (setq r (tblnext "LAYER")))
          (setq e (entnext))
          (while e
            (mcp:snap-write f (mcp:arr (list "E" nil (entget e))))
            (setq n (1+ n) e (entnext e)))
          (if blocks
            (progn
              (setq r (tblnext "BLOCK" T))
              (while r
                (setq name (cdr (assoc 2 r)))
                (if (and (= 0 (logand (cdr (assoc 70 r)) 4))   ; xref degil
                         (not (wcmatch name "`*D*")))           ; olcu bloklari degil
                  (progn
                    (mcp:snap-write f (mcp:arr (list "B" name
                      (vl-remove-if (function (lambda (p) (member (car p) '(-1 -2)))) r))))
                    (setq e (cdr (assoc -2 r)))
                    (while e
                      (mcp:snap-write f (mcp:arr (list "E" name (entget e))))
                      (setq nb (1+ nb) e (entnext e)))))
                (setq r (tblnext "BLOCK")))))))
    nil))
  (close f)
  (if (vl-catch-all-error-p ok) (mcp:fail (vl-catch-all-error-message ok)))
  (mcp:obj (list (cons "path" path) (cons "entities" n) (cons "block_entities" nb))))

;;; ---- Gorunum / dosya / genel ----

(defun mcp:zoom-window (p1 p2)
  (mcp:with-cmd (function (lambda () (command "_.ZOOM" "_W" (mcp:upt p1) (mcp:upt p2)))))
  T)

(defun mcp:zoom-extents ()
  (mcp:with-cmd (function (lambda () (command "_.ZOOM" "_E"))))
  T)

(defun mcp:save (path overwrite)
  (if (and path (/= path "") (not overwrite) (findfile path))
    (mcp:fail (strcat "Bu dosya zaten var: " path)))
  (cond
    ((and path (/= path ""))
     (mcp:with-cmd
       (function
         (lambda (/ k)
           (command "_.SAVEAS" "" path)
           (setq k 0)
           ;; "dosya var, uzerine yaz?" sorusu gelirse evet de
           (while (and (> (getvar "CMDACTIVE") 0) (< k 3))
             (command "_Y")
             (setq k (1+ k)))))))
    ((= (getvar "DWGTITLED") 1)
     (mcp:with-cmd (function (lambda () (command "_.QSAVE")))))
    (T (mcp:fail "Cizim hic kaydedilmemis; 'path' parametresi verin.")))
  (strcat (getvar "DWGPREFIX") (getvar "DWGNAME")))

(defun mcp:command (args / marker)
  (setq marker (entlast))
  (mcp:with-cmd (function (lambda () (apply 'command args))))
  (mcp:obj (list (cons "new_entities" (mcp:arr (mcp:handles-after marker))))))

;;; --------------------------------------------------------------------------
;;;  Istek isleme ve komutlar
;;; --------------------------------------------------------------------------

(defun mcp:eval-text (txt)
  (if (or (null txt) (= txt "")) (mcp:fail "Bos istek."))
  (eval (read txt)))

(defun mcp:process (name / dir id path txt res js out tmp)
  (setq dir  (mcp:dir)
        id   (substr name 5 (- (strlen name) 8))   ; req-<id>.lsp
        path (strcat dir "/" name)
        txt  (mcp:read-file path))
  (vl-file-delete path)
  (setq mcp:*err* nil mcp:*marked* nil)
  (setq res (vl-catch-all-apply 'mcp:eval-text (list txt)))
  ;; Komut iptali sonrasi (exit) bazen yutulur; mcp:fail'in biraktigi hatayi yine de raporla.
  (setq out
    (if (or (vl-catch-all-error-p res) mcp:*err*)
      (strcat "{\"ok\":false,\"error\":"
              (mcp:json-str (if mcp:*err* mcp:*err* (vl-catch-all-error-message res)))
              "}")
      (progn
        (setq js (vl-catch-all-apply 'mcp:json (list res)))
        (if (vl-catch-all-error-p js)
          (strcat "{\"ok\":false,\"error\":"
                  (mcp:json-str (strcat "Sonuc JSON'a cevrilemedi: "
                                        (vl-catch-all-error-message js)))
                  "}")
          (strcat "{\"ok\":true,\"result\":" js "}")))))
  (if mcp:*marked* (vl-catch-all-apply 'mcp:mark-done nil))
  ;; Her yanita cizim adi, yukleme kimligi ve geri alma isareti bilgisini ekle
  (setq out (strcat (substr out 1 (1- (strlen out)))
                    ",\"dwg\":" (mcp:json-str (getvar "DWGNAME"))
                    ",\"sid\":" (mcp:json-str mcp:*sid*)
                    ",\"marked\":" (if mcp:*marked* "true" "false") "}"))
  (setq tmp (strcat dir "/res-" id ".tmp"))
  (mcp:write-file tmp out)
  (vl-file-rename tmp (strcat dir "/res-" id ".json"))
  (redraw)
  (princ))

;; MCPRUN: bekleyen istekleri isler ve HEMEN biter (dongu yok, AutoCAD
;; kilitlenmez). MCP sunucusu her istekten sonra bu komutu AutoCAD'e
;; otomatik yazdirir.
(defun c:MCPRUN (/ *error* ce dir files n)
  (setq ce (getvar "CMDECHO") n 0)
  (defun *error* (msg)
    (setvar "CMDECHO" ce)
    (if (and msg (not (wcmatch (strcase msg) "*CANCEL*,*QUIT*,*EXIT*,*BREAK*")))
      (princ (strcat "\nMCP hata: " msg)))
    (princ))
  (setvar "CMDECHO" 0)
  (setq dir (mcp:dir))
  (while (setq files (vl-directory-files dir "req-*.lsp" 1))
    (foreach f (vl-sort files '<)
      (mcp:process f)
      (setq n (1+ n))))
  (setvar "CMDECHO" ce)
  (princ (strcat "\nMCP: " (itoa n) " istek islendi."))
  (princ))

;; Eski surumle uyumluluk: artik baslatma gerekmiyor.
(defun c:MCPSTART ()
  (princ "\nMCPSTART artik gerekmiyor; kopru her istekte MCPRUN ile otomatik tetiklenir.")
  (princ))

(defun c:MCPSTATUS ()
  (princ (strcat "\nacad-mcp " mcp:*version*
                 "\nKlasor : " (mcp:dir)
                 "\nKlasor var mi: " (if (vl-file-directory-p (mcp:dir)) "evet" "hayir")))
  (princ))

;; Yukleme sirasinda klasoru hazirla ve sunucuya "LISP yuklu" isareti birak
(if (mcp:ensure-dir)
  (mcp:write-file (strcat (mcp:dir) "/status.txt")
                  (strcat "loaded " mcp:*version*)))

(princ "\nacad-mcp yuklendi. Claude'dan gelen istekler otomatik islenecek.")
(princ)
