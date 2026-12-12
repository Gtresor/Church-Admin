# Class Diagram — New Life Church Portal

Open in VS Code and press `Ctrl+Shift+V` to preview.

```mermaid
classDiagram
    direction TB

    %% ── ABSTRACT BASE CLASSES ─────────────────────────────────────────────

    class UUIDTimestampModel {
        <<abstract>>
        +UUID id
        +DateTime created_at
        +DateTime updated_at
    }

    class ProtectedSacramentModel {
        <<abstract>>
        +delete() raises ValidationError
    }

    UUIDTimestampModel <|-- ProtectedSacramentModel

    %% ── DJANGO BUILT-INS ──────────────────────────────────────────────────

    class User {
        <<Django built-in>>
        +str username
        +str email
        +str first_name
        +str last_name
        +bool is_staff
        +bool is_superuser
        +bool is_active
    }

    class ContentType {
        <<Django built-in>>
        +str app_label
        +str model
    }

    %% ── CONSTANTS (not a DB model) ────────────────────────────────────────

    class SacramentStatus {
        <<constants>>
        +PENDING = "Pending"
        +APPROVED = "Approved"
        +REJECTED = "Rejected"
        +SCHEDULED = "Scheduled"
        +COMPLETED = "Completed"
        +CANCELLED = "Cancelled"
        +MARRIED = "Married"
    }

    %% ── PEOPLE ────────────────────────────────────────────────────────────

    class Person {
        +str first_name
        +str last_name
        +str gender
        +date date_of_birth
        +str nationality
        +str phone
        +str email
        +str marital_status
        +str spouse_name
        +str occupation
        +str emergency_contact_name
        +str emergency_contact_phone
        +bool is_member
        +bool is_visitor
        +bool is_child_profile
        +date first_visit_date
        +int visit_count
        +date date_joined
        +bool is_active
    }

    class MemberAccount {
        +ImageField profile_photo
    }

    class AdminProfile {
        +ImageField profile_photo
    }

    class Officiant {
        +str name
        +str title
        +ImageField signature_image
        +bool is_active
    }

    class OfficiantUnavailability {
        +date start_date
        +date end_date
        +str reason
        +covers(day) bool
    }

    UUIDTimestampModel <|-- Person
    UUIDTimestampModel <|-- MemberAccount
    UUIDTimestampModel <|-- AdminProfile
    UUIDTimestampModel <|-- Officiant
    UUIDTimestampModel <|-- OfficiantUnavailability

    MemberAccount "1" --> "1" User : user (OneToOne)
    MemberAccount "1" --> "1" Person : person (OneToOne)
    AdminProfile "1" --> "1" User : user (OneToOne)

    %% ── SCHEDULING ────────────────────────────────────────────────────────

    class AvailableSlot {
        +str activity_type
        +date date
        +time time
        +bool is_available
    }

    class BlackoutDate {
        +date date
        +str reason
        +str activity_type
    }

    UUIDTimestampModel <|-- AvailableSlot
    UUIDTimestampModel <|-- BlackoutDate

    %% ── SACRAMENTS ────────────────────────────────────────────────────────

    class Baptism {
        +date request_date
        +str status
        +date baptism_date
        +str officiant
        +str location
        +str witnesses
        +bool preparation_completed
        +str register_number
        +str admin_comment
        +bool certificate_generated
        +save() assigns register_number on completion
    }

    class BaptismStatusHistory {
        +str action
        +str from_status
        +str to_status
        +str comment
    }

    class BabyDedication {
        +str scripture_reference
        +str scripture_text
        +date request_date
        +str status
        +date dedication_date
        +str officiant
        +str single_parent_reason
        +str register_number
        +str admin_comment
        +bool certificate_generated
        +int MAX_CHILD_AGE = 5
        +officiant_display
        +parents
        +save() assigns DED register number
    }

    class DedicationStatusHistory {
        +str action
        +str from_status
        +str to_status
        +str comment
    }

    class Wedding {
        +str groom_church_name
        +str bride_church_name
        +date wedding_date
        +time wedding_time
        +str officiant
        +str witnesses
        +bool counselling_completed
        +date civil_marriage_date
        +file civil_marriage_certificate
        +str register_number
        +FileField groom_health_document
        +FileField bride_health_document
        +ImageField couple_photo
        +str status
        +str marriage_resolution
        +date resolution_date
        +bool certificate_generated
        +str admin_comment
        +save() assigns register_number when married
    }

    class CounsellingSession {
        +date date
        +time time
        +str location
        +str topic
        +str status
        +bool groom_attended
        +bool bride_attended
        +str notes
        +both_attended
    }

    class WeddingStatusHistory {
        +str action
        +str from_status
        +str to_status
        +str comment
    }

    class WeddingRequest {
        +str submitter_role
        +bool partner_is_member
        +JSON partner_non_member_data
        +str partner_gender_expected
        +bool partner_consented
        +DateTime partner_consented_at
        +UUID partner_invite_code
        +ImageField couple_photo
        +FileField submitter_health_document
        +FileField partner_health_document
        +str status
        +str admin_comment
        +transition_to(new_status)
        +save() runs full_clean
        +delete() Pending only
    }

    ProtectedSacramentModel <|-- Baptism
    ProtectedSacramentModel <|-- BabyDedication
    ProtectedSacramentModel <|-- Wedding
    ProtectedSacramentModel <|-- WeddingRequest
    UUIDTimestampModel <|-- BaptismStatusHistory
    UUIDTimestampModel <|-- DedicationStatusHistory
    UUIDTimestampModel <|-- WeddingStatusHistory

    Baptism "N" --> "1" Person : person
    Baptism "N" --> "0..1" AvailableSlot : available_slot
    Baptism "N" --> "0..1" Officiant : officiant_obj
    BaptismStatusHistory "N" --> "1" Baptism : baptism
    BaptismStatusHistory "N" --> "0..1" User : actor

    BabyDedication "N" --> "1" Person : child
    BabyDedication "N" --> "0..1" Person : father
    BabyDedication "N" --> "0..1" Person : mother
    BabyDedication "N" --> "0..1" AvailableSlot : available_slot
    BabyDedication "N" --> "0..1" Officiant : officiant_obj
    DedicationStatusHistory "N" --> "1" BabyDedication : dedication
    DedicationStatusHistory "N" --> "0..1" User : actor

    Wedding "N" --> "1" Person : groom
    Wedding "N" --> "1" Person : bride
    Wedding "N" --> "0..1" AvailableSlot : available_slot
    Wedding "0..1" --> "0..1" WeddingRequest : wedding_request (OneToOne)
    Wedding "N" --> "0..1" Officiant : officiant_obj
    Wedding "N" --> "0..1" Officiant : counselling_pastor
    CounsellingSession "N" --> "1" Wedding : wedding
    CounsellingSession "N" --> "0..1" Officiant : officiant
    UUIDTimestampModel <|-- CounsellingSession
    Officiant "0..1" --> "0..1" User : user (pastor login)
    OfficiantUnavailability "N" --> "1" Officiant : officiant
    WeddingStatusHistory "N" --> "1" Wedding : wedding
    WeddingStatusHistory "N" --> "0..1" User : actor

    WeddingRequest "N" --> "1" Person : submitter
    WeddingRequest "N" --> "0..1" Person : partner
    WeddingRequest "N" --> "0..1" AvailableSlot : available_slot

    %% ── CERTIFICATES ──────────────────────────────────────────────────────

    class Certificate {
        +str certificate_number
        +str service_type
        +UUID object_id
        +date issued_date
        +str design_template
        +FileField certificate_file
        +ImageField qr_code_image
        +bool is_valid
        +str revoked_reason
        +save() auto-generates certificate_number
    }

    ProtectedSacramentModel <|-- Certificate

    Certificate "N" --> "1" ContentType : content_type
    Certificate "N" ..> "1" Baptism : linked_object (GFK)
    Certificate "N" ..> "1" BabyDedication : linked_object (GFK)
    Certificate "N" ..> "1" Wedding : linked_object (GFK)

    %% ── ACTIVITY & NOTIFICATIONS ──────────────────────────────────────────

    class ActivityLog {
        +str action
        +str category
        +str description
        +bool is_read
    }

    class MemberNotification {
        +str category
        +str message
        +bool is_read
    }

    UUIDTimestampModel <|-- ActivityLog
    UUIDTimestampModel <|-- MemberNotification

    ActivityLog "N" --> "0..1" User : actor
    MemberNotification "N" --> "1" User : user
```

---

## Relationship Key

| Notation | Meaning |
|---|---|
| `<\|--` | Inheritance (extends) |
| `"1" --> "1"` | OneToOneField |
| `"N" --> "1"` | ForeignKey (many-to-one) |
| `"N" --> "0..1"` | ForeignKey nullable |
| `..>` | GenericForeignKey (runtime-resolved, not enforced at DB level) |

## Notes

- **`UUIDTimestampModel`** is the base for all models — every table has a UUID primary key, `created_at`, and `updated_at`.
- **`ProtectedSacramentModel`** extends the base and overrides `delete()` to raise `ValidationError`, making records immutable (except `WeddingRequest` in `Pending` status, which allows physical deletion).
- **`Wedding`** is the single wedding model. It is created when a `WeddingRequest` is approved (linked through `wedding_request`) or directly by an admin. Lifecycle: Approved → Scheduled → Married, or Cancelled; a marriage can later be resolved as Divorced or Annulled. Marking married requires the wedding date, a recorded civil marriage and counselling signed off by the counselling pastor.
- **`Officiant.user`** links a pastor to a login (not staff). The pastor portal shows their services and counselling sessions, lets them mark days away (`OfficiantUnavailability`), decline a service with a reason, and run counselling. Staff cannot book a pastor on a day they are away or at a time they are already busy.
- **`CounsellingSession`** is a pre-marital counselling meeting booked by the wedding's `counselling_pastor`. Its `notes` are private to that pastor: staff and the couple see only dates, statuses and attendance.
- **`BaptismStatusHistory` / `DedicationStatusHistory` / `WeddingStatusHistory`** keep one row per admin or member action, so notes and status changes are never overwritten.
- **`Certificate.linked_object`** is a `GenericForeignKey` — it can point to a `Baptism`, `BabyDedication`, or `Wedding` record depending on `service_type`. The dashed arrows (`..>`) represent this runtime polymorphism.
- **`SacramentStatus`** is a plain Python class of string constants, not a database model. It is referenced as a status field value across all sacrament models.
