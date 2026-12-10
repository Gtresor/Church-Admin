# System Sequence Diagrams — New Life Church Portal

Open this file in VS Code and press `Ctrl+Shift+V` to preview all diagrams.

---

## 1 — Member Registration

```mermaid
sequenceDiagram
    actor M as New Member
    participant S as System
    participant DB as Database
    participant N as Notifications

    M->>S: GET /register/member/
    S-->>M: Registration form

    M->>S: POST (name, DOB, email/phone, username, password)

    S->>S: Validate fields (required, formats, password ≥ 8 chars, username unique)

    alt Validation fails
        S-->>M: Error — re-render form with message
    end

    S->>DB: Query Person WHERE is_member=True AND is_active=True<br/>AND name+DOB match AND email/phone match
    DB-->>S: candidates

    alt No match found
        S-->>M: "No active church member record matches your details"
    else Multiple matches
        S-->>M: "Multiple records matched — contact admin"
    else Person already has a login account
        S-->>M: Redirect → Login ("Account already exists")
    else Exactly 1 match
        S->>DB: Update Person (nationality, address, occupation, emergency contact…)
        S->>DB: CREATE User (username, password, email)
        S->>DB: CREATE MemberAccount (user → person, OneToOne)
        S->>N: send_welcome(person, username)
        S->>DB: Write ActivityLog (action=create, category=member)
        S->>S: Auto-login user (login(request, user))
        S-->>M: Redirect → Member Dashboard
    end
```

---

## 2 — Baptism Request Lifecycle

```mermaid
sequenceDiagram
    actor M as Member
    actor A as Admin
    participant S as System
    participant DB as Database
    participant N as Notifications

    rect rgb(220, 240, 255)
        Note over M,S: Member Submission Path
        M->>S: POST /portal/member/baptism/request/
        S->>DB: Check existing Baptism for this Person
        alt Existing record (not Cancelled)
            S-->>M: Error "You already have a baptism request"
        else No blocking record
            S->>DB: CREATE Baptism (status=Pending, slot optional)
            S->>N: notify_admin_new_baptism(baptism, review_url)
            S->>DB: Write ActivityLog
            S-->>M: "Baptism request submitted" → Dashboard
        end
    end

    rect rgb(255, 240, 220)
        Note over A,S: Admin Direct-Create Path (no member request needed)
        A->>S: POST /portal/admin/baptisms/create/
        Note over S: Admin selects existing Person OR fills manual form
        S->>DB: Check Baptism already exists for this person
        alt Already exists
            S-->>A: Error "Already has a baptism record"
        else
            S->>DB: CREATE Baptism (status=Pending)
            S-->>A: Redirect → Baptism list
        end
    end

    Note over A,S: Admin Review Lifecycle

    A->>S: POST /portal/admin/baptisms/{id}/  action=approve
    S->>DB: Baptism.status = Approved
    S->>N: send_baptism_status + notify_member("approved")
    S->>DB: Write ActivityLog
    S-->>A: Updated review page

    A->>S: POST action=schedule  (slot + officiant required)
    S->>DB: AvailableSlot.is_available = False
    S->>DB: Baptism (status=Scheduled, baptism_date=slot.date, officiant)
    S->>N: notify_member("Baptism scheduled for DATE")
    S->>DB: Write ActivityLog
    S-->>A: Updated review page

    M->>S: GET /portal/member/baptism/status/
    S-->>M: Status page — "Scheduled · DATE"

    A->>S: POST action=complete
    S->>DB: Baptism.status = Completed
    S->>N: notify_member("Baptism marked as completed")
    S->>DB: Write ActivityLog
    S-->>A: Updated review page

    A->>S: POST /portal/admin/baptisms/{id}/certificate/
    S->>S: Check status ∈ {Scheduled, Completed} AND baptism_date set
    S->>S: generate_baptism_certificate(baptism, "baptism_og")
    Note over S: Build PDF (ReportLab) → Generate QR PNG → Save both files
    S->>DB: CREATE/UPDATE Certificate (file, qr_code, certificate_number)
    S->>DB: Write ActivityLog
    S-->>A: "Baptism certificate generated"

    M->>S: GET /portal/member/certificates/
    S-->>M: Certificate list with Download button
```

---

## 3 — Wedding Request Lifecycle

```mermaid
sequenceDiagram
    actor M as Member (Submitter)
    actor P as Partner (Member)
    actor A as Admin
    participant S as System
    participant DB as Database
    participant N as Notifications

    rect rgb(220, 240, 255)
        Note over M,S: Submit Wedding Request
        M->>S: POST /portal/member/wedding/request/
        S->>DB: Check active WeddingRequest (Pending/Approved) for this person
        S->>S: _is_married(member_person)

        alt Active request exists OR already married
            S-->>M: Error → Dashboard
        else Passes all checks
            alt Partner is a church member
                S->>DB: Lookup partner Person (is_member=True)
            else Partner is non-member
                S->>DB: CREATE Person for partner (is_member=False)
                Note over DB: Non-member data also saved as JSON<br/>in partner_non_member_data field
            end
            S->>DB: CREATE WeddingRequest (status=Pending, partner_invite_code=UUID)
            S->>N: send_partner_invite(wrequest, invite_url)
            S->>N: notify_admin_new_wedding_request(wrequest, review_url)
            S->>DB: Write ActivityLog
            S-->>M: Redirect → Wedding Status page
        end
    end

    rect rgb(220, 255, 220)
        Note over P,S: Partner Consent (member partner only)
        P->>S: GET /portal/wedding/invite/{invite_code}/
        Note over S: Only @login_required — any logged-in user can open
        S->>DB: Lookup WeddingRequest by partner_invite_code
        S-->>P: Consent form

        P->>S: POST (agree=on, partner_health_document optional)
        S->>DB: WeddingRequest (partner_consented=True, partner_consented_at=now)
        S-->>P: "Confirmed!" → Dashboard
    end

    rect rgb(255, 240, 220)
        Note over A,S: Admin Reviews and Approves Request
        A->>S: GET /portal/admin/wedding-requests/{id}/
        S-->>A: Request review page

        A->>S: POST action=approve
        S->>S: _is_married(groom)
        S->>S: _is_married(bride)  [if bride is a member]

        alt Either party is currently married
            S-->>A: Error "currently married — cannot approve"
        else Both clear
            S->>DB: CREATE Wedding (groom, bride, status=Approved)
            S->>DB: UPDATE WeddingRequest (status=Approved)
            S->>N: send_wedding_approved + notify_member(submitter)
            S->>DB: Write ActivityLog
            S-->>A: Redirect → Wedding Review page
        end
    end

    rect rgb(245, 230, 255)
        Note over A,S: Admin Schedules Wedding
        A->>S: POST action=schedule  (wedding_date + officiant required)
        S->>DB: Wedding (status=Scheduled, wedding_date, officiant)
        S->>N: send_wedding_scheduled
        S->>N: notify_member(groom, "scheduled for DATE")
        S->>N: notify_member(bride, "scheduled for DATE")
        S->>DB: Write ActivityLog
        S-->>A: "Wedding updated"
    end

    M->>S: GET /portal/member/wedding/request/{id}/status/
    S->>DB: Lookup linked Wedding (groom+bride pair match)
    S-->>M: "Your wedding has been scheduled!" card with date + officiant

    rect rgb(255, 220, 220)
        Note over A,S: Admin Marks Married
        A->>S: POST action=mark_married
        S->>DB: Wedding.status = Married
        S->>N: notify_member(groom, "Congratulations! Marriage recorded")
        S->>N: notify_member(bride, "Congratulations! Marriage recorded")
        S->>DB: Write ActivityLog
        S-->>A: "Wedding updated"
    end

    M->>S: GET /portal/member/wedding/request/{id}/status/
    S->>DB: Lookup linked Wedding + Certificate (if any)
    S-->>M: "Congratulations! Your marriage has been registered" card<br/>+ Download Certificate button (if cert file exists)
```

---

## 4 — Baby Dedication Lifecycle

```mermaid
sequenceDiagram
    actor M as Member (Parent)
    actor A as Admin
    participant S as System
    participant DB as Database
    participant N as Notifications

    M->>S: POST /portal/member/dedication/request/
    S->>S: Validate (child info, father name, mother name,<br/>scripture reference + text — all required)

    alt Validation fails
        S-->>M: Error — re-render form
    else
        S->>DB: CREATE Person for child (is_child_profile=True)
        Note over S,DB: Father: use submitter's own Person if name matches,<br/>otherwise CREATE new Person (gender=Male)
        Note over S,DB: Mother: same logic (gender=Female)
        S->>DB: CREATE BabyDedication (status=Pending, slot optional)
        S->>N: notify_admin_new_dedication(ded, review_url)
        S->>DB: Write ActivityLog
        S-->>M: "Dedication request submitted" → Dashboard
    end

    A->>S: POST /portal/admin/dedications/{id}/  action=approve
    S->>DB: BabyDedication.status = Approved
    S->>N: send_dedication_status + notify_member
    S->>DB: Write ActivityLog
    S-->>A: Updated review page

    A->>S: POST action=schedule  (slot + officiant required)
    S->>DB: AvailableSlot.is_available = False
    S->>DB: BabyDedication (status=Scheduled, dedication_date=slot.date, officiant)
    S->>N: notify_member("Dedication scheduled for DATE")
    S->>DB: Write ActivityLog
    S-->>A: Updated review page

    A->>S: POST action=complete
    S->>DB: BabyDedication.status = Completed
    S->>N: notify_member("Dedication marked as completed")
    S-->>A: Updated review page

    A->>S: POST /portal/admin/dedications/{id}/certificate/
    S->>S: generate_dedication_certificate(ded, "dedication_og")
    Note over S: Draw Baby Dedication OG.png background<br/>Poppins text: child name, dates (ordinal), scripture (35-char wrap)<br/>Signatures: officiant line + father + mother<br/>Footer: certificate number
    S->>S: Generate QR code PNG → verify URL
    S->>DB: CREATE/UPDATE Certificate (file, qr_code, certificate_number)
    S->>DB: Write ActivityLog
    S-->>A: "Dedication certificate generated"

    M->>S: GET /portal/member/dedication/{id}/status/
    S-->>M: Status page with Download Certificate button

    Note over M,A: Rejection & Resubmission Path
    A->>S: POST action=reject  (comment required)
    S->>DB: BabyDedication.status = Rejected
    S->>N: notify_member("Dedication request not approved")
    S-->>A: Updated

    M->>S: GET /portal/member/dedication/{id}/edit/
    S->>S: Guard: status must be Rejected AND member must be father or mother
    S-->>M: Edit form

    M->>S: POST (updated child name, scripture reference, scripture text)
    S->>DB: Update Person (child name)
    S->>DB: BabyDedication (status=Pending, admin_comment cleared)
    S-->>M: "Resubmitted" → Dashboard
```

---

## 5 — Certificate Generation (Internal Flow)

```mermaid
sequenceDiagram
    actor A as Admin
    participant V as View Layer
    participant SVC as certificates.py
    participant RL as ReportLab Canvas
    participant QR as qrcode library
    participant DB as Database

    A->>V: POST /portal/admin/{baptisms|dedications|weddings}/{id}/certificate/

    V->>V: Status & date guard
    Note over V: Baptism → status ∈ {Scheduled, Completed} AND date set<br/>Dedication → no status restriction<br/>Wedding → date check (see Diagram 6)

    V->>SVC: generate_{type}_certificate(sacrament, design_template)

    SVC->>DB: Get or create Certificate record<br/>(certificate_number auto-generated if new)

    SVC->>SVC: _render_pdf_bytes(certificate, draw_fn)
    SVC->>RL: canvas.Canvas(BytesIO, pagesize)
    Note over RL: Page sizes:<br/>baptism_og → A5 portrait (419×595 pt)<br/>dedication_og → A5 landscape (595×419 pt)<br/>wedding_og → A5 landscape (595×419 pt)

    SVC->>RL: draw_fn(canvas, certificate)
    Note over RL: 1. drawImage — background PNG<br/>2. setFont / drawCentredString / drawString — Poppins text<br/>3. drawImage — officiant signature (if found by name match)<br/>4. line() — signature underline<br/>5. drawRightString — certificate number footer

    RL-->>SVC: PDF bytes (BytesIO)

    SVC->>SVC: _qr_content(certificate_number)
    SVC->>SVC: Build URL → {SITE_BASE_URL}/verify/{number}/
    SVC->>QR: QRCode.add_data(url).make_image()
    QR-->>SVC: QR PNG bytes

    SVC->>DB: Certificate.certificate_file.save(pdf_bytes)
    SVC->>DB: Certificate.qr_code_image.save(qr_png)
    SVC->>DB: Certificate.save(update_fields=[file, qr_code, updated_at])

    V->>DB: Write ActivityLog (action=generate, category=certificate)
    V-->>A: Success message → Redirect to review page
    Note over A: Latest certificate shown on review page<br/>Member sees Download button on their portal
```

---

## 6 — Wedding Certificate Date Override

```mermaid
sequenceDiagram
    actor A as Admin
    participant S as System
    participant DB as Database

    A->>S: POST /portal/admin/weddings/{id}/certificate/<br/>(admin_override not submitted)

    S->>DB: Fetch Wedding record
    S->>S: days_until = wedding_date − today

    alt wedding_date is not set
        Note over S: No date check — proceed directly to generation
    else days_until > 10 AND admin_override ≠ "true"
        S-->>A: Warning message:<br/>"Wedding is {N} days away (DATE).<br/>Check 'Admin Override' to generate early."
        Note over A: Admin sees warning banner on review page<br/>with 'Admin Override' checkbox

        A->>S: POST same URL with admin_override=true
        S->>S: admin_override == "true" → bypass date check
    else days_until ≤ 10
        Note over S: Within 10-day window — no override needed
    end

    S->>S: generate_wedding_certificate(wedding, "wedding_og")
    Note over S: Build PDF → QR code → Save Certificate files
    S->>DB: CREATE/UPDATE Certificate
    S->>DB: Write ActivityLog (action=generate, category=certificate)
    S-->>A: "Wedding certificate generated" → Redirect to review page
```
