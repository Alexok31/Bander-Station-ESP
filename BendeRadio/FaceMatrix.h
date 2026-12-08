#pragma once

#include "RadioConfig.h"
#include "SplitMatrix.h"

using FaceMatrix = SplitMatrix<RadioConfig::matrixMouthModuleCount, RadioConfig::matrixEyeModuleCount,
                               RadioConfig::mtrxCs, RadioConfig::mtrxEyesCs,
                               RadioConfig::mtrxDat, RadioConfig::mtrxClk>;
static_assert(FaceMatrix::modules == RadioConfig::matrixModuleCount, "Face module count mismatch");
static_assert(RadioConfig::analyzWidth == RadioConfig::matrixMouthModuleCount * 8, "Mouth width mismatch");
