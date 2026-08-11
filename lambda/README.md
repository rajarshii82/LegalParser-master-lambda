# Lambda Deployment Units

Each folder is isolated for SAM packaging and has its own `requirements.txt`.

## Handlers

- `DeleteFilesAndProjs/DeleteFilesAndProjs.handler`
- `DbStatusUpdate/DbStatusUpdate.handler`
- `Feedback/Feedback.handler`
- `ProjectStructureMaintenanceAPI/main.handler`
- `UploadValidationApi/main.handler`
- `ConnectLambda/ConnectLambda.handler`
- `DisconnectLambda/DisconnectLambda.handler`
- `NotificationLambda/NotificationLambda.handler`
- `ContractMetadataUserConfirmation/ContractMetadataUserConfirmation.handler`

`mangum` is only required by the FastAPI functions:

- `DeleteFilesAndProjs`
- `DbStatusUpdate`
- `Feedback`
- `ProjectStructureMaintenanceAPI`
- `UploadValidationApi`
- `ContractMetadataUserConfirmation`

The WebSocket functions are plain Lambda handlers:

- `ConnectLambda`
- `DisconnectLambda`
- `NotificationLambda`

## SAM Notes

`DeleteFilesAndProjs`, `DbStatusUpdate`, `Feedback`,
`ProjectStructureMaintenanceAPI`, `UploadValidationApi`, `ConnectLambda`, and
`DisconnectLambda`, `NotificationLambda`, and
`ContractMetadataUserConfirmation` are configured as normal zip Lambdas. On
Windows, still build them with `sam build --use-container` so `psycopg`,
`psycopg2`, and `cryptography` are resolved as Linux-compatible wheels.

## Commands

```powershell
sam build --use-container
sam deploy --guided
```
